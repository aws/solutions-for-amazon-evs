"""Reads a VMware inventory from an RVTools export.

RVTools writes one workbook with a sheet per inventory view. Two sheets are
read: vInfo, one row per virtual machine, and vHost, one row per host. From
vInfo the sizer takes each machine's vCPU, memory, consumed storage (In Use, or
provisioned when the In Use column is absent), power state, template flag, and
cluster. From vHost it takes each host's physical core count,
which gives the measured vCPU-to-core ratio per cluster.

Column headers vary a little between RVTools versions, so each field is matched
against a short list of known header names, case-insensitively.
"""

import math
import re

from openpyxl import load_workbook

MIB_PER_GIB = 1024.0
MIB_PER_TIB = 1024.0 * 1024.0

# vSphere cluster services (vCLS) agent VMs, by their own generated names:
# vCLS-<uuid> (a 8-4-4-4-12 hex UUID) on vSphere 7.0U3 and later, and vCLS (<n>)
# before it. The pattern matches only these exact agent forms, so a customer VM
# whose name merely begins with "vCLS-" (for example vCLS-dc01 or vCLS-1) is not
# mistaken for one and stays in the sizing.
_VCLS_RE = re.compile(
    r"vCLS-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
    r"|vCLS \(\d+\)$",
    re.IGNORECASE,
)


class InventoryError(Exception):
    """Raised when the export cannot be read as a sizable inventory."""


def _num(value):
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else 0.0
    text = str(value).strip().replace(",", "")
    if not text:
        return 0.0
    try:
        result = float(text)
    except ValueError:
        return 0.0
    return result if math.isfinite(result) else 0.0


def _is_non_numeric(value):
    """True when a cell holds content that _num cannot read as a number.

    A None or blank cell reads as absent, not as a bad value, so it is not
    flagged. Numbers and numeric text, including thousands separators, pass.
    """
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return False
    text = str(value).strip().replace(",", "")
    if not text:
        return False
    try:
        float(text)
    except ValueError:
        return True
    return False


def _blank(value):
    """True when a cell holds no value: None, or whitespace only. A cell that
    holds a number (including zero) or any text is not blank."""
    if value is None:
        return True
    if isinstance(value, (int, float)):
        return False
    return str(value).strip() == ""


def _bad_value(value):
    """True when a cell holds a number that cannot be a demand figure: not finite
    (nan or inf) or negative. Text and blank cells are handled separately."""
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return (not math.isfinite(value)) or value < 0
    text = str(value).strip().replace(",", "")
    if not text:
        return False
    try:
        result = float(text)
    except ValueError:
        return False
    return (not math.isfinite(result)) or result < 0


def _truthy(value):
    return str(value).strip().lower() in ("true", "1", "yes")


def _find_sheet(book, name):
    for title in book.sheetnames:
        if title.strip().lower() == name.lower():
            return book[title]
    return None


def _header_index(sheet):
    index = {}
    header = next(sheet.iter_rows(min_row=1, max_row=1), None)
    if header is None:
        return index
    for position, cell in enumerate(header):
        if cell.value is not None:
            index[str(cell.value).strip().lower()] = position
    return index


def _column(index, *candidates):
    for candidate in candidates:
        position = index.get(candidate.lower())
        if position is not None:
            return position
    return None


def _cell(row, position):
    if position is None or position >= len(row):
        return None
    return row[position]


def _host_cores_by_cluster(book):
    sheet = _find_sheet(book, "vHost")
    if sheet is None:
        # No vHost sheet: host core counts are unavailable, so the CPU overcommit
        # ratio cannot be measured. The reader falls back to the default planning
        # ratio rather than failing.
        return {}, 0.0
    index = _header_index(sheet)
    cluster_col = _column(index, "cluster")
    cores_col = _column(index, "# cores", "cores")
    cpu_col = _column(index, "# cpu", "cpu")
    per_cpu_col = _column(index, "cores per cpu")
    cores = {}
    total = 0.0
    for row in sheet.iter_rows(min_row=2, values_only=True):
        if row is None or all(value is None for value in row):
            continue
        cluster = _cell(row, cluster_col)
        cluster = str(cluster).strip() if cluster is not None else ""
        host_cores = _num(_cell(row, cores_col))
        if host_cores == 0.0 and cpu_col is not None and per_cpu_col is not None:
            host_cores = _num(_cell(row, cpu_col)) * _num(_cell(row, per_cpu_col))
        cores[cluster] = cores.get(cluster, 0.0) + host_cores
        total += host_cores
    return cores, total


def _format_ratio(ratio):
    if ratio <= 0:
        return "1:1"
    if round(ratio) >= 1 and abs(ratio - round(ratio)) < 0.05:
        return "{}:1".format(int(round(ratio)))
    if ratio >= 1:
        return "{:.1f}:1".format(ratio)
    return "1:{}".format(max(1, int(round(1.0 / ratio))))


class ClusterInventory:
    def __init__(self, name):
        self.name = name
        self.vm_count = 0
        self.powered_on_vm_count = 0
        self.sized_vm_count = 0
        self.vcpu = 0
        self.memory_gib = 0.0
        self.storage_tib = 0.0
        self.powered_on_vcpu = 0
        self.measured_ratio = 0.0
        self.measured_text = "1:1"
        # One (vCPU, memory GiB) pair per virtual machine that is sized, kept so
        # the engine can bin-pack the machines onto hosts rather than only divide
        # aggregate demand by host capacity.
        self.items = []


class Inventory:
    def __init__(self, file_name):
        self.file_name = file_name
        self.format = "rvtools-xlsx"
        self.raw_vm_count = 0
        self.clusters = []
        # True when host core counts were available to measure CPU overcommit;
        # False when the run fell back to the default planning ratio.
        self.measured_overcommit_available = True
        # True when the export has at least one storage column (In Use or
        # Provisioned). Names of sized machines whose In Use and Provisioned values
        # were both blank, so they were sized with no storage.
        self.storage_column_present = True
        self.rows_missing_storage = []
        # Names of machines that would be sized but have no usable CPU or memory
        # (blank or zero), so they are excluded from sizing and reported here.
        self.rows_zero_compute = []
        # Distinct Powerstate spellings that are not recognized (not poweredOn,
        # poweredOff, or suspended); such rows are treated as not powered on.
        self.unrecognized_powerstates = []


def read_rvtools(path, include_inactive=False, cpu_overcommit="measured", default_overcommit="4:1"):
    """Read the export at path into an Inventory.

    include_inactive controls whether powered-off and suspended machines count
    toward demand. Templates always count toward storage only. vSphere cluster
    services (vCLS) agent VMs are counted in the raw total but excluded from
    sizing, so the raw count reconciles while the agents add no demand.

    cpu_overcommit and default_overcommit govern the CPU ratio when no vHost host
    core counts are present: the ratio cannot be measured, so each cluster falls
    back to default_overcommit and the inventory records that it was not measured.
    """
    import os

    book = load_workbook(path, read_only=True, data_only=True)
    vinfo = _find_sheet(book, "vInfo")
    if vinfo is None:
        raise InventoryError("The export has no vInfo sheet. vInfo is required.")

    index = _header_index(vinfo)
    name_col = _column(index, "vm")
    power_col = _column(index, "powerstate")
    template_col = _column(index, "template")
    cpu_col = _column(index, "cpus")
    mem_col = _column(index, "memory")
    prov_col = _column(index, "provisioned mib", "provisioned mb", "provisioned")
    inuse_col = _column(index, "in use mib", "in use mb")
    cluster_col = _column(index, "cluster")
    if cpu_col is None or mem_col is None:
        raise InventoryError(
            "The vInfo sheet is missing a required column (CPUs or Memory)."
        )
    # The Cluster column is optional: when it is absent every virtual machine
    # falls into a single cluster.

    cores_by_cluster, total_cores = _host_cores_by_cluster(book)

    clusters = {}
    raw_vm_count = 0
    total_powered_on_vcpu = 0
    storage_column_present = inuse_col is not None or prov_col is not None
    rows_missing_storage = []
    rows_zero_compute = []
    unrecognized_powerstates = set()

    for row in vinfo.iter_rows(min_row=2, values_only=True):
        if row is None or all(value is None for value in row):
            continue
        name = _cell(row, name_col)
        name = str(name).strip() if name is not None else ""
        is_vcls = bool(_VCLS_RE.match(name))

        cluster_name = _cell(row, cluster_col)
        cluster_name = str(cluster_name).strip() if cluster_name is not None else ""
        if not cluster_name:
            cluster_name = "unassigned"

        power_cell = _cell(row, power_col)
        power_text = str(power_cell).strip() if power_cell is not None else ""
        is_on = power_text.lower() == "poweredon"
        if power_text and power_text.lower() not in ("poweredon", "poweredoff", "suspended"):
            unrecognized_powerstates.add(power_text)
        is_template = _truthy(_cell(row, template_col)) if template_col is not None else False
        vcpu = int(round(_num(_cell(row, cpu_col))))
        mem_gib = _num(_cell(row, mem_col)) / MIB_PER_GIB
        # Consumed storage: In Use when it holds a value, else the provisioned
        # value for that row. A blank In Use cell falls back to provisioned so a
        # populated provisioned column is not lost; a sized row with neither is
        # recorded below so it can be reported rather than silently sized as zero.
        in_use_cell = _cell(row, inuse_col) if inuse_col is not None else None
        prov_cell = _cell(row, prov_col) if prov_col is not None else None
        storage_mib = _num(in_use_cell) if not _blank(in_use_cell) else _num(prov_cell)
        storage_tib = storage_mib / MIB_PER_TIB

        cluster = clusters.get(cluster_name)
        if cluster is None:
            cluster = clusters[cluster_name] = ClusterInventory(cluster_name)

        raw_vm_count += 1
        cluster.vm_count += 1
        if is_on:
            cluster.powered_on_vm_count += 1

        counts_for_sizing = (is_on or include_inactive) and not is_template and not is_vcls
        if counts_for_sizing and (vcpu == 0 or mem_gib == 0):
            # A machine that would be sized but has no usable CPU or memory (blank
            # or zero) cannot be sized meaningfully, so exclude it and report it
            # rather than sizing it as a zero-demand VM that silently undercounts.
            rows_zero_compute.append(name)
            counts_for_sizing = False
        if counts_for_sizing:
            cluster.sized_vm_count += 1
            cluster.vcpu += vcpu
            cluster.memory_gib += mem_gib
            cluster.storage_tib += storage_tib
            # Per-machine storage travels with the machine, so a split sizes each
            # child cluster from the storage of the machines actually placed on it.
            cluster.items.append((vcpu, mem_gib, storage_tib))
            if storage_column_present and _blank(in_use_cell) and _blank(prov_cell):
                rows_missing_storage.append(name)
        elif is_template:
            cluster.storage_tib += storage_tib

        if is_on and not is_template and not is_vcls:
            cluster.powered_on_vcpu += vcpu
            total_powered_on_vcpu += vcpu

    if not clusters:
        raise InventoryError("The vInfo sheet has no virtual machines to size.")

    from .engine import parse_ratio
    fallback_ratio = parse_ratio(default_overcommit)
    overcommit_available = total_cores > 0
    env_ratio = (total_powered_on_vcpu / total_cores) if total_cores > 0 else 0.0
    for cluster in clusters.values():
        if not overcommit_available:
            # No host core data anywhere: the ratio cannot be measured, so fall
            # back to the default planning ratio instead of failing.
            cluster.measured_ratio = fallback_ratio
            cluster.measured_text = ("not measured (no vHost data); default {} applied"
                                     .format(_format_ratio(fallback_ratio)))
            continue
        cluster_cores = cores_by_cluster.get(cluster.name, 0.0)
        if cluster_cores > 0:
            cluster.measured_ratio = cluster.powered_on_vcpu / cluster_cores
        else:
            cluster.measured_ratio = env_ratio
        # A cluster with no powered-on workload has no basis for a ratio. Fall back
        # to the environment-wide ratio, or to one-to-one when that is unavailable,
        # so the ratio is always usable and never zero.
        if cluster.measured_ratio <= 0:
            cluster.measured_ratio = env_ratio if env_ratio > 0 else 1.0
        # Floor the measured ratio at 1:1. A source that is underused (fewer
        # powered-on vCPU than physical cores, so a ratio below 1:1) would otherwise
        # plan for more cores per vCPU than the workload itself needs and inflate the
        # host count; a sizing never plans for less than one-to-one.
        cluster.measured_ratio = max(1.0, cluster.measured_ratio)
        cluster.measured_text = _format_ratio(cluster.measured_ratio)

    inventory = Inventory(os.path.basename(path))
    inventory.raw_vm_count = raw_vm_count
    inventory.measured_overcommit_available = overcommit_available
    inventory.storage_column_present = storage_column_present
    inventory.rows_missing_storage = rows_missing_storage
    inventory.rows_zero_compute = rows_zero_compute
    inventory.unrecognized_powerstates = sorted(unrecognized_powerstates)
    # Largest workload first, so the primary cluster leads and carries the
    # management footprint by default. Ties break on name for a stable order.
    inventory.clusters = sorted(clusters.values(), key=lambda c: (-c.vcpu, c.name))
    return inventory


def validate_rvtools(path, storage_layout=None):
    """Check an export is readable and has the sheets and columns the sizer needs.

    Returns a list of plain-language problems; an empty list means the export
    can be sized. This runs before sizing so a bad input is reported up front.

    storage_layout is the layout the run will size for. The local and supplemental
    layouts size workload storage on vSAN, so an export with no storage column at
    all cannot be sized for them and is reported here; the diskless layout places
    all storage externally and does not need one.
    """
    problems = []
    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except Exception as error:
        return ["The file could not be opened as an Excel workbook ({}).".format(type(error).__name__)]

    vinfo = _find_sheet(book, "vInfo")
    if vinfo is None:
        problems.append("The vInfo sheet is missing.")
    else:
        index = _header_index(vinfo)
        # Cluster is optional: when absent every virtual machine falls into one
        # cluster. vHost is optional too: without it the CPU overcommit ratio
        # cannot be measured and the sizer falls back to the default planning ratio.
        for column in ("Powerstate", "CPUs", "Memory"):
            if _column(index, column) is None:
                problems.append("The vInfo sheet has no '{}' column.".format(column))
        has_row = any(
            row and any(value is not None for value in row)
            for row in vinfo.iter_rows(min_row=2, values_only=True)
        )
        if not has_row:
            problems.append("The vInfo sheet has no virtual machine rows.")

        # Reject unusable values in the required numeric columns. _num reads an
        # unparseable or non-finite cell as zero, so without this a machine with a
        # non-numeric, non-finite (nan/inf), or negative CPUs, Memory, or storage
        # value would be sized as if it had none and the run would exit cleanly. A
        # blank cell is allowed here: blank CPU or Memory is excluded and reported
        # by the reader, and blank storage falls back to the other column. The
        # storage check covers both In Use and Provisioned, since a row can fall
        # back from one to the other.
        name_col = _column(index, "vm")
        cpu_col = _column(index, "cpus")
        mem_col = _column(index, "memory")
        inuse_col = _column(index, "in use mib", "in use mb")
        prov_col = _column(index, "provisioned mib", "provisioned mb", "provisioned")
        storage_col = inuse_col if inuse_col is not None else prov_col
        if storage_layout in ("local", "supplemental") and storage_col is None:
            problems.append(
                "The vInfo sheet has no storage column (In Use MiB or Provisioned MiB). The {} "
                "storage layout sizes workload storage on vSAN, so a storage column is required; "
                "re-export with the storage columns, or size with --storage-layout diskless."
                .format(storage_layout))
        bad = []
        for row in vinfo.iter_rows(min_row=2, values_only=True):
            if row is None or all(value is None for value in row):
                continue
            vm_name = _cell(row, name_col)
            vm_name = str(vm_name).strip() if vm_name is not None else ""
            for label, position in (("CPUs", cpu_col), ("Memory", mem_col),
                                    ("Storage", inuse_col), ("Storage", prov_col)):
                if position is None:
                    continue
                value = _cell(row, position)
                if _is_non_numeric(value):
                    bad.append("{} '{}' = '{}' (not a number)".format(label, vm_name, value))
                elif _bad_value(value):
                    bad.append("{} '{}' = '{}' (must be zero or more and finite)".format(label, vm_name, value))
        if bad:
            shown = "; ".join(bad[:10])
            suffix = " (and {} more)".format(len(bad) - 10) if len(bad) > 10 else ""
            problems.append(
                "The vInfo sheet has invalid values in required columns: {}{}.".format(shown, suffix))

    return problems
