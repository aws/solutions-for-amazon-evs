"""The sizing engine.

Turns an inventory and a resolved set of inputs into the sizing output. For each
cluster the engine produces one option per instance type, ordered fewest hosts
first, and reports the limiting resource, projected utilization, and the
Consumed, Reserved, and Free breakdown for cores, memory, and storage.

The active host count comes from bin packing the virtual machines onto hosts by
cores and memory, so the result reflects how machines actually fit rather than
only how aggregate demand divides into host capacity.
The reserved host for vSphere HA is added on top, and storage, which is a shared
vSAN pool rather than a per-host resource, is sized against the cluster total.

The per-machine and per-host quantities:

  cores     a host offers physical cores plus a multithreading allowance, less
            any CPU headroom. A machine's core demand is vCPU divided by the
            overcommit ratio and multiplied by the CPU utilization factor,
            whether the ratio is measured or a planning value.
  memory    a host offers its DRAM, less the hypervisor overhead, times the
            memory tiering factor on local-NVMe host types (the diskless r7i
            types have no NVMe to tier and keep their raw DRAM). A machine's
            memory demand is configured memory times the memory utilization
            factor, divided by the memory overcommit ratio.
  storage   the cluster offers raw vSAN capacity, less the global metadata and
            the capped operations and host rebuild reserve, times compression,
            divided by the protection multiplier and the log-structured
            filesystem overhead. The reserve scales with cluster size. Every host
            contributes disk to the shared vSAN pool, including the vSphere HA
            reserved host. Diskless hosts and the diskless layout put all storage
            on external storage, which is reported but not sized into hosts.

The management appliances are added to each EVS environment's management cluster
as individual VMs, bin-packed with its workload VMs and charged at full
reservation (no overcommit, no utilization factor).
"""

import math

from . import __version__


def parse_ratio(text):
    """Parse a ratio such as '1.25:1' or a plain number into a float. The
    denominator must be nonzero and the result must be a finite number; either
    failure raises ValueError so the caller can reject the input."""
    text = str(text).strip()
    if ":" in text:
        left, right = text.split(":", 1)
        left, right = float(left), float(right)
        if right == 0:
            raise ValueError("ratio denominator must not be zero: {!r}".format(text))
        value = left / right
    else:
        value = float(text)
    if not math.isfinite(value):
        raise ValueError("ratio must be a finite number: {!r}".format(text))
    return value


def _tib(gib):
    return gib / 1024.0


def _pct(part, total):
    return round(100.0 * part / total, 2) if total else 0.0


def _ratio_text(ratio):
    if ratio <= 0:
        return "1:1"
    if round(ratio) >= 1 and abs(ratio - round(ratio)) < 0.05:
        return "{}:1".format(int(round(ratio)))
    if ratio >= 1:
        return "{:.1f}:1".format(ratio)
    return "1:{}".format(max(1, int(round(1.0 / ratio))))


CONSTANT_KEYS = [
    "hyperThreadingWeightPct", "cpuHeadroomPct", "systemMemoryOverheadPct",
    "globalMetadataPct", "logStructuredFilesystemOverheadPct",
    "operationsReservePerHostGB", "operationsReserveDrivePct",
    "operationsReserveDriveMetadataPct", "operationsReserveDriveCapGB",
    "hostRebuildReserveHosts", "reserveCapPct",
    "compressionRatio", "cpuUtilizationPct",
    "memoryUtilizationPct", "externalStorageEfficiencyPct", "reservedHostsPerCluster",
    "maxClusterSizeHosts", "maxVmsPerHost", "minHostsPerCluster", "vsanArchitecture",
    "raidPolicy",
]

SEARCH_CAP = 100000


class Unit:
    """A grouping of demand that is sized as one cluster."""

    def __init__(self, name, vcpu, memory_gib, storage_tib, sized_vm_count,
                 measured_ratio, first, items):
        self.name = name
        self.vcpu = vcpu
        self.memory_gib = memory_gib
        self.storage_tib = storage_tib
        self.sized_vm_count = sized_vm_count
        self.measured_ratio = measured_ratio
        self.first = first
        # (vCPU, memory GiB, storage TiB) per sized virtual machine, used for bin packing.
        self.items = items
        # True for the sizer-made group of source clusters below the minimum size;
        # only that group may be divided in the source layout.
        self.combined = False


# The name of the sizer-made cluster that holds the source clusters too small to
# meet the minimum cluster size on any host type.
COMBINED = "Combined small clusters"

# How many times the engine corrects and re-checks one host type's placement
# before it reports the placement problems it could not correct.
MAX_PLACEMENT_PASSES = 10


def _suffix(index):
    """The child-cluster suffix for a zero-based index: a, b, ..., z, aa, ab, ..."""
    letters, n = "", index + 1
    while n:
        n, rest = divmod(n - 1, 26)
        letters = chr(ord("a") + rest) + letters
    return letters


class Member:
    """One cluster as placed on a host type: a group of one unit's virtual
    machines, whether it hosts its environment's management appliances, and its
    sizing from Engine._size_one."""

    def __init__(self, unit_index, order, name, ids, items, storage_tib):
        self.unit_index = unit_index
        self.order = order          # position among the unit's clusters, for listing
        self.name = name
        self.ids = ids              # indices of the unit's machines this cluster holds
        self.items = items
        self.storage_tib = storage_tib
        self.mgmt = False
        self.sized = None


class Engine:
    def __init__(self, config, job, cli):
        self.config = config
        self.job = job
        self.cli = cli
        c = config.constants
        self.ht = c["hyperThreadingWeightPct"] / 100.0
        self.head = c["cpuHeadroomPct"] / 100.0
        self.sys_ovh = c["systemMemoryOverheadPct"] / 100.0
        self.global_metadata = c["globalMetadataPct"] / 100.0
        self.lfs = c["logStructuredFilesystemOverheadPct"] / 100.0
        self.ops_per_host_gb = c["operationsReservePerHostGB"]
        self.ops_drive_pct = c["operationsReserveDrivePct"] / 100.0
        self.ops_drive_meta_pct = c["operationsReserveDriveMetadataPct"] / 100.0
        self.ops_drive_cap_gb = c["operationsReserveDriveCapGB"]
        self.rebuild_hosts = c["hostRebuildReserveHosts"]
        self.reserve_cap = c["reserveCapPct"] / 100.0
        self.comp = c["compressionRatio"]
        self.cpu_util = c["cpuUtilizationPct"] / 100.0
        self.mem_util = c["memoryUtilizationPct"] / 100.0
        self.ext_eff = c["externalStorageEfficiencyPct"] / 100.0
        self.reserved = c["reservedHostsPerCluster"]
        self.max_cluster = c["maxClusterSizeHosts"]
        self.max_env = c["maxHostsPerEnvironment"]
        self.max_vms = c["maxVmsPerHost"]
        self.min_hosts = c["minHostsPerCluster"]
        self.auto_threshold = c["autoVsanPolicyThresholdHosts"]

        self.mem_oc = parse_ratio(cli["memoryOvercommit"])
        self.disk_oc = parse_ratio(cli["diskOvercommit"])
        self.cpu_measured = str(cli["cpuOvercommit"]).strip().lower() == "measured"
        self.cpu_ratio = None if self.cpu_measured else parse_ratio(cli["cpuOvercommit"])
        self.layout = job["clusterLayout"]
        self.vcf_version = job["vcfVersion"]
        self.storage_layout = cli["storageLayout"]
        self.external_share = (cli["externalSharePct"] / 100.0) if cli["externalSharePct"] is not None else None
        self.policy = cli["vsanStoragePolicy"]
        self._policy_map = dict(cli.get("_policyByCluster") or {})
        self.tiering_on = str(cli["memoryTiering"]).strip().lower() == "on"
        self._tier_full = config.memory_tiering()["effectiveMemoryFactor"]
        self._tiering_set = set(cli.get("_tieringClusters") or [])
        # The vSAN policy and memory tiering can be set per cluster. These hold the
        # values in force for the cluster being sized; they default to the
        # environment-wide settings and are reset for each cluster in _option.
        self._cur_policy = self.policy
        self._cur_tier = self._tier_full if self.tiering_on else 1.0
        self.model = cli["managementDeploymentModel"]
        self.size = cli["vcfDeploymentSize"]
        # The pooled layout's maximum hosts per cluster. The source layout keeps each
        # source cluster whole and uses it only for its pooled comparison, at the
        # shipped default (the command line sets that for source runs).
        self.cluster_size = cli["maxClusterSize"]
        self.max_options = cli["maxOptions"]
        # Set by the CLI when CPU overcommit was requested as measured but no host
        # core data was available, so the run fell back to the default planning ratio.
        self.overcommit_fallback = bool(cli.get("_overcommitFallback"))
        # Cluster names to size (None means all), passed by the command line. The
        # VCF version is always one the command line accepted (validated there), so
        # it always has a cataloged management footprint.
        self._selected = cli.get("_selectedClusters")
        # (cluster, host type, count) for virtual machines too large for one host
        # of that type, collected while sizing and reported in the notes.
        self._oversized = []
        # Instance types the job's Region does not offer, filled in build_result.
        self._excluded_types = []
        # Names of sized machines with no usable storage value, filled in
        # build_result when the layout sizes storage, and reported in the notes.
        self._missing_storage_names = []
        # Names of machines excluded for having no usable CPU or memory, and the
        # source clusters folded into the combined small-cluster unit; both filled
        # during build_result and reported in the notes.
        self._zero_compute_names = []
        self._combined_clusters = []
        # Per host type id, the checked placement of every cluster: the record
        # validate_sizing re-checks, its open problems, and the number of passes it
        # took to settle. Filled in build_result for each host type that can size the
        # estate; never written to the output.
        self.placement = {}
        # Set in build_result for the notes: the host types on which the source
        # layout divided the combined small-cluster group, and the fewest-host
        # option's placement summary.
        self._divided = []
        self._placement_summary = None

    # Per-host usable capacity and bin packing.

    def _host_core_capacity(self, phys):
        """Usable core-equivalents on one active host, after the multithreading
        allowance and any CPU headroom."""
        return phys * (1 + self.ht) * (1 - self.head)

    def _tier_for(self, host):
        """The memory tiering factor for this host type. Tiering uses local NVMe
        as a second memory tier, so only local-NVMe (non-diskless) types tier; the
        diskless r7i types keep their raw DRAM even when tiering is on."""
        return self._cur_tier if host["memoryTieringCapable"] else 1.0

    def _host_memory_capacity(self, host):
        """Usable memory on one active host, after the system overhead and the
        memory tiering factor in force for this cluster and host type."""
        return host["dramGiB"] * self._tier_for(host) * (1 - self.sys_ovh)

    def _bin_pack(self, items, cap_core, cap_mem, cap_count):
        """Pack (core, memory) items onto hosts, fewest hosts first.

        Best-fit-decreasing: items are placed largest first, each into the host
        left with the least headroom that still holds it, within the per-host
        core, memory, and virtual-machine-count limits. This mirrors how a
        scheduler fills hosts and so reflects the fragmentation that aggregate
        demand divided by host capacity does not. Returns the number of hosts
        and the count of items too large for any single host of this type.
        """
        if cap_core <= 0 or cap_mem <= 0 or cap_count <= 0:
            return 0, 0
        order = sorted(items, key=lambda it: (max(it[0] / cap_core, it[1] / cap_mem),
                                              it[0] + it[1]), reverse=True)
        bins = []  # each: [core remaining, memory remaining, VM slots remaining]
        oversized = 0
        for core, mem in order:
            if core > cap_core or mem > cap_mem:
                oversized += 1
                bins.append([cap_core - core, cap_mem - mem, cap_count - 1])
                continue
            best, best_score = None, None
            for current in bins:
                if current[0] >= core and current[1] >= mem and current[2] >= 1:
                    score = (current[0] - core) / cap_core + (current[1] - mem) / cap_mem
                    if best_score is None or score < best_score:
                        best, best_score = current, score
            if best is None:
                best = [cap_core, cap_mem, cap_count]
                bins.append(best)
            best[0] -= core
            best[1] -= mem
            best[2] -= 1
        return len(bins), oversized

    def _bin_pack_balanced(self, items, cap_core, cap_mem, cap_count):
        """Pack (core, memory) items onto hosts opening the demand floor first.

        An alternative to best-fit-decreasing that avoids stranding cores or
        memory on lopsided estates: open the demand floor of
        max(ceil(core demand / core capacity), ceil(memory demand / memory
        capacity)) hosts, then place each machine largest first on the open
        host whose free capacity best matches the machine's shape (the highest
        dot product of the machine's core and memory share against the host's
        free core and memory share), adding a host only when none fits. Returns
        the number of hosts. The engine runs this beside _bin_pack and keeps the
        fewer result, so it can only lower a count, never raise one.
        """
        if cap_core <= 0 or cap_mem <= 0 or cap_count <= 0 or not items:
            return 0
        tot_core = sum(c for c, _ in items)
        tot_mem = sum(m for _, m in items)
        floor = max(math.ceil(tot_core / cap_core), math.ceil(tot_mem / cap_mem), 1)
        order = sorted(items, key=lambda it: it[0] / cap_core + it[1] / cap_mem, reverse=True)
        bins = [[cap_core, cap_mem, cap_count] for _ in range(floor)]
        for core, mem in order:
            if core > cap_core or mem > cap_mem:
                # Too large for any host; give it its own host, as _bin_pack does.
                bins.append([cap_core - core, cap_mem - mem, cap_count - 1])
                continue
            best, best_score = None, None
            for current in bins:
                if current[0] >= core and current[1] >= mem and current[2] >= 1:
                    score = ((core / cap_core) * (current[0] / cap_core)
                             + (mem / cap_mem) * (current[1] / cap_mem))
                    if best_score is None or score > best_score:
                        best, best_score = current, score
            if best is None:
                best = [cap_core, cap_mem, cap_count]
                bins.append(best)
            best[0] -= core
            best[1] -= mem
            best[2] -= 1
        return len(bins)

    def _raid5_multiplier(self, n):
        """The vSAN ESA RAID-5 capacity multiplier for a cluster of n hosts.

        RAID-5 is adaptive on the ESA: a 2+1 stripe on small clusters
        (smallClusterMaxHosts hosts or fewer) consumes 1.5x, and a 4+1 stripe
        above that consumes 1.25x. Using the 1.25x value on a small cluster
        would undersize its storage."""
        entry = self.config.vsan_policies()["values"]["ftt1-raid5"]
        small = entry.get("smallClusterMultiplier", entry["multiplier"])
        max_small = entry.get("smallClusterMaxHosts", 0)
        return small if n <= max_small else entry["multiplier"]

    def _multiplier(self, n):
        policies = self.config.vsan_policies()
        if self._cur_policy == "auto":
            key = policies["autoBelowThreshold"] if n < self.auto_threshold else policies["autoAtOrAboveThreshold"]
        else:
            key = self._cur_policy
        entry = policies["values"][key]
        multiplier = self._raid5_multiplier(n) if key == "ftt1-raid5" else entry["multiplier"]
        return multiplier, entry["faultTolerance"]

    def _storage_reserves(self, host, raw, n):
        """Reserved vSAN capacity, in TiB, for a cluster of n hosts of this type.

        Returns (global metadata, operations reserve, host rebuild reserve,
        capped reserve). Global metadata is a flat share of raw capacity. The
        operations reserve is a per-host charge plus two per-drive charges, each
        per-drive charge capped. The host rebuild reserve keeps one host's raw
        capacity free per cluster so vSAN can rebuild a failed host's data. The
        operations and host rebuild reserves are held together to at most
        reserveCapPct of raw, which binds on small clusters. Sources: VMware ESA
        capacity overheads and Broadcom KB 326889."""
        raw_total = raw * n
        global_metadata = self.global_metadata * raw_total
        drives = host.get("vsanDrives", 0) * n
        drive_gb = host.get("vsanDriveSizeGB", 0)
        per_drive_gb = (min(self.ops_drive_pct * drive_gb, self.ops_drive_cap_gb)
                        + min(self.ops_drive_meta_pct * drive_gb, self.ops_drive_cap_gb))
        ops_gb = n * self.ops_per_host_gb + drives * per_drive_gb
        # The operations reserve is stated in decimal GB; carry it to binary TiB.
        ops_reserve = ops_gb * 1e9 / (1024.0 ** 4)
        host_rebuild = raw * self.rebuild_hosts
        capped = min(ops_reserve + host_rebuild, self.reserve_cap * raw_total)
        return global_metadata, ops_reserve, host_rebuild, capped

    def _usable_storage(self, host, raw, n):
        # Usable vSAN DATA capacity across all n hosts, in stored-data terms:
        # raw capacity less the global metadata and the capped operations plus
        # host rebuild reserve, with compression, the protection multiplier, and
        # the log-structured filesystem overhead applied. Every host contributes
        # disk to the shared vSAN pool, including the vSphere HA reserved host.
        multiplier, _ = self._multiplier(n)
        global_metadata, _ops, _rebuild, capped = self._storage_reserves(host, raw, n)
        usable_physical = max(0.0, raw * n - global_metadata - capped)
        return usable_physical * self.comp / (multiplier * (1.0 + self.lfs))

    def _management_appliance_items(self, first):
        """The management appliances for this environment, each node as one
        (vCPU, memory GiB) VM item, plus their totals (vCPU, memory GiB, storage
        TiB). The bin packer places each appliance node like any workload VM, at
        full reservation (no overcommit or utilization factor); the first cluster
        of the environment carries them. Empty when management is none or this is
        not the first cluster."""
        if not first or self.model == "none":
            return [], 0.0, 0.0, 0.0
        appliances = self.config.management_appliances(self.vcf_version, self.model, self.size)
        items, vcpu, mem, storage_gib = [], 0.0, 0.0, 0.0
        for appl in appliances:
            for _ in range(int(appl["nodes"])):
                items.append((float(appl["vcpu"]), float(appl["memoryGiB"])))
                vcpu += float(appl["vcpu"])
                mem += float(appl["memoryGiB"])
                storage_gib += float(appl["storageGiB"])
        return items, vcpu, mem, _tib(storage_gib)

    def _min_hosts(self, first, raw):
        # High availability management needs its host minimum wherever its storage
        # lives: the appliances must survive a host failure, so the HA floor applies
        # to external-storage clusters (diskless and FSx host types) as well as vSAN
        # ones, not only when there is a local vSAN datastore.
        if first and self.model == "ha":
            return self.min_hosts["haWithVsan"]
        if raw == 0:
            return self.min_hosts["simpleNoVsan"]
        return self.min_hosts["simpleWithVsan"]

    def _size_one(self, host, items, storage_tib, measured_ratio, first, name):
        """Size one cluster onto one host type, with no splitting.

        In the default supplemental layout storage does not drive the host count:
        hosts are sized on CPU, memory, and the per-cluster minimum, the vSAN pool
        is filled to its usable capacity, and any workload data that does not fit is
        reported as required external storage rather than adding hosts. The local
        layout, and supplemental with an explicit --external-share, keep a fixed
        vSAN share and grow hosts to fit it (local keeps everything on vSAN); the
        diskless layout and diskless host types place all data externally.
        """
        phys = host["physicalCores"]
        vcpu = sum(it[0] for it in items)
        memory_gib = sum(it[1] for it in items)
        sized_count = len(items)
        appl_items, mgmt_vcpu, mgmt_mem, mgmt_data = self._management_appliance_items(first)
        workload_data = storage_tib / self.disk_oc
        total_data = workload_data + mgmt_data

        ratio = (measured_ratio if measured_ratio > 0 else 1.0) if self.cpu_measured else self.cpu_ratio
        # The CPU utilization factor applies in both modes: measured and planning.
        core_factor = self.cpu_util / ratio
        mem_factor = self.mem_util / self.mem_oc
        cores_req = vcpu * core_factor + mgmt_vcpu
        mem_req = memory_gib * mem_factor + mgmt_mem

        # Active hosts come from bin packing the virtual machines onto hosts. Each
        # management appliance node is one more VM item (at full reservation, no
        # overcommit or utilization factor), placed by the same packer; the per-host,
        # core, and memory aggregates are floors the packing cannot beat.
        host_core = self._host_core_capacity(phys)
        host_mem = self._host_memory_capacity(host)
        pack_items = [(it[0] * core_factor, it[1] * mem_factor) for it in items] + appl_items
        packed, _packed_oversized = self._bin_pack(pack_items, host_core, host_mem, self.max_vms)
        # A second, balanced placement can pack lopsided estates into fewer hosts;
        # keep whichever placement uses fewer hosts.
        balanced = self._bin_pack_balanced(pack_items, host_core, host_mem, self.max_vms)
        if balanced:
            packed = min(packed, balanced)
        # A machine is oversized when it cannot physically fit one host of this type:
        # its raw vCPU exceeds the host's logical processors, or its raw memory
        # exceeds the host's memory (DRAM, times the memory-tiering factor when
        # tiering is on). This is the raw physical limit, independent of the
        # overcommit and utilization factors that scale demand for the host count.
        mem_fit_cap = host["dramGiB"] * self._tier_for(host)
        oversized = sum(1 for it in items
                        if it[0] > host["logicalProcessors"] or it[1] > mem_fit_cap)
        if oversized:
            self._oversized.append((name, host["id"], oversized))

        agg_cpu = math.ceil(cores_req / host_core) if host_core > 0 else 0
        agg_mem = math.ceil(mem_req / host_mem) if host_mem > 0 else 0
        total_vm_count = sized_count + len(appl_items)
        agg_count = math.ceil(total_vm_count / self.max_vms) if total_vm_count else 0
        active = max(packed, agg_cpu, agg_mem, agg_count)

        diskless = host["diskless"] or self.storage_layout == "diskless"
        raw = 0.0 if diskless else host["rawVsanTiB"]
        # Memory tiering dedicates whole NVMe device(s) per host to the tier; those
        # drives are removed from vSAN and cannot be shared, so the host's vSAN raw
        # capacity and per-drive operations reserve both drop to the remaining drives.
        # Size this option on an effective host with the tier drives taken out.
        if not diskless and self._tier_for(host) != 1.0:
            tier_drives = int(self.config.memory_tiering().get("tierDrives", 0))
            full_drives = host.get("vsanDrives", 0)
            eff_drives = max(0, full_drives - tier_drives)
            scale = eff_drives / full_drives if full_drives else 0.0
            host = dict(host, vsanDrives=eff_drives, rawVsanTiB=host["rawVsanTiB"] * scale)
            raw = host["rawVsanTiB"]
        lo = self._min_hosts(first, raw)
        # An explicitly chosen vSAN policy raises the floor to its host minimum (for
        # example FTT:2 RAID:6 needs 6 hosts, FTT:2 RAID:1 needs 5). The automatic
        # policy is selected from the host count, so its minimum is already honored
        # by the policy threshold and needs no extra floor here.
        if raw > 0 and self._cur_policy != "auto":
            lo = max(lo, self.config.vsan_policies()["values"][self._cur_policy].get("minHosts", 0))
        hosts = max(active + self.reserved, lo)

        grew_for_storage = False
        if diskless:
            vsan_data, external_data = 0.0, total_data
        elif self.storage_layout == "local" or self.external_share is not None:
            # A fixed vSAN share, with hosts grown to fit it. local keeps everything
            # on vSAN (share 0); supplemental with an explicit --external-share moves
            # that fraction to external storage and keeps the rest on vSAN.
            share = 0.0 if self.storage_layout == "local" else self.external_share
            vsan_data = workload_data * (1 - share) + mgmt_data
            external_data = workload_data * share
            before = hosts
            while hosts < SEARCH_CAP and self._usable_storage(host, raw, hosts) < vsan_data:
                hosts += 1
            grew_for_storage = hosts > before
        else:
            # Supplemental (default), no explicit share: size on CPU and memory, fill
            # vSAN to its usable capacity on those hosts, and spill the remainder to
            # external storage, so storage never raises the host count.
            usable = self._usable_storage(host, raw, hosts)
            vsan_data = min(total_data, usable)
            external_data = max(0.0, total_data - usable)

        # The reported limiting resource is one of cores, memoryTiB, or storageTiB.
        # When the per-cluster host floor sets the count, the option still reports
        # the larger of the CPU and memory demand axes. _floored records that the
        # floor was binding; it is an internal signal for combine-tiny and is
        # stripped before the option is serialized.
        floored = not grew_for_storage and hosts == lo and active + self.reserved <= lo
        if grew_for_storage:
            limiting = "storageTiB"
        else:
            limiting = "cores" if agg_cpu >= agg_mem else "memoryTiB"

        resources = self._breakdown(host, hosts, cores_req, mem_req, vsan_data,
                                    external_data, mgmt_vcpu, mgmt_mem, mgmt_data, raw)
        if raw == 0:
            fault, architecture = "external storage", "external"
        else:
            _, fault = self._multiplier(hosts)
            architecture = "vSAN {}".format(self.config.constants["vsanArchitecture"])
        return {
            "hosts": hosts,
            "active": hosts - self.reserved,
            "reserved": self.reserved,
            "faultTolerance": fault,
            "vsanArchitecture": architecture,
            "limitingResource": limiting,
            "utilizationPct": self._utilization(resources),
            "resources": resources,
            "_floored": floored,
        }

    def _resolve_cluster_settings(self, name):
        """Fix the vSAN policy and tiering for the named cluster before sizing it.

        A per-cluster override wins over the environment-wide setting. Child
        clusters of a split inherit the parent's settings, which is why this is
        resolved once per source cluster in _option rather than per child."""
        self._cur_policy = self._policy_map.get(name, self.policy)
        tiering = self.tiering_on or name in self._tiering_set
        self._cur_tier = self._tier_full if tiering else 1.0

    # Placement: clusters on hosts, and clusters in environments.

    def _env_cap(self):
        """The most hosts one EVS environment holds."""
        return min(self.max_env, self.max_cluster)

    def _cluster_cap(self):
        """The pooled layout's most hosts per cluster: --max-cluster-size, within
        the environment maximum."""
        return min(self.cluster_size, self.max_env, self.max_cluster)

    def _size_group(self, host, unit, items, storage_tib, mgmt, name):
        """Size one group of a unit's virtual machines as one cluster, with the
        unit's vSAN policy and memory tiering, and with the management appliances
        as individual VMs when mgmt is set."""
        self._resolve_cluster_settings(unit.name)
        sized = self._size_one(host, items, storage_tib, unit.measured_ratio, mgmt, name)
        sized.pop("_floored", None)  # internal signal, not part of the option output
        return sized

    def _group_storage(self, unit, group):
        """The storage a group of a unit's machines carries: each machine's own
        storage travels with the machine, and the unit's storage that belongs to no
        sized machine (templates, counted for storage only) is shared in proportion
        to the group's machine count. A group of all the unit's machines carries the
        unit's whole storage."""
        if len(group) == len(unit.items):
            return unit.storage_tib
        n = len(unit.items)
        extra = max(0.0, unit.storage_tib - sum(it[2] for it in unit.items))
        return sum(it[2] for it in group) + (extra * len(group) / n if n else 0.0)

    def _size_member(self, host, units, member):
        unit = units[member.unit_index]
        return self._size_group(host, unit, member.items, member.storage_tib, member.mgmt, member.name)

    def _new_member(self, host, units, index, order, name, ids, mgmt):
        unit = units[index]
        items = [unit.items[i] for i in ids]
        member = Member(index, order, name, ids, items, self._group_storage(unit, items))
        member.mgmt = mgmt
        member.sized = self._size_member(host, units, member)
        return member

    @staticmethod
    def _by_size(items):
        """The indices of the machines, largest first by vCPU plus memory."""
        return sorted(range(len(items)), key=lambda i: items[i][0] + items[i][1], reverse=True)

    @staticmethod
    def _spaced_picks(total, count):
        """count positions spread evenly across total positions; all of them when
        count is total or more."""
        if count >= total:
            return list(range(total))
        return sorted({min(total - 1, int((i + 0.5) * total / count)) for i in range(count)})

    def _spaced(self, remaining, count):
        """Take count machines spread evenly across remaining (machine indices ordered
        by size), so the group holds the same mix of machine sizes as the pool and
        packs as tightly as the pool as a whole. Returns (group, the rest, still
        ordered)."""
        picks = self._spaced_picks(len(remaining), count)
        chosen = set(picks)
        return [remaining[i] for i in picks], [m for i, m in enumerate(remaining) if i not in chosen]

    def _largest_fit(self, host, unit, remaining, cap, mgmt, name):
        """The most machines, spread evenly across remaining (see _spaced), that one
        cluster of at most cap hosts holds, with the management appliances as
        individual VMs when mgmt is set. 0 when not even one machine fits.

        The search gallops (1, 2, 4, 8, ... machines) until a group no longer fits,
        then halves the gap, so every trial group stays within about twice one
        cluster's worth of machines however large the pool is."""
        total = len(remaining)

        def fits(count):
            items = [unit.items[remaining[i]] for i in self._spaced_picks(total, count)]
            return self._size_group(host, unit, items, self._group_storage(unit, items),
                                    mgmt, name)["hosts"] <= cap

        if total == 0 or not fits(1):
            return 0
        low, step = 1, 1  # low always fits
        while low < total:
            high = min(total, low + step)
            if not fits(high):
                break
            low, step = high, step * 2
        else:
            return total
        while high - low > 1:  # low fits, high does not
            middle = (low + high) // 2
            if fits(middle):
                low = middle
            else:
                high = middle
        return low

    def _fill_environments(self, host, units, index, cap):
        """Divide one pooled unit's machines into clusters of at most cap hosts and
        pack the clusters whole into EVS environments.

        Clusters are filled one at a time, each to the cap, with machines spread
        evenly across the size-ordered pool, so every cluster holds the pool's mix
        of machine sizes. A filled cluster joins the first open environment with
        room for all of its hosts. When no open environment has room, it opens a new
        environment and is filled again as that environment's management cluster:
        the management appliances are packed in with its machines as individual
        VMs, within the same cap. The last cluster holds the remaining machines and
        is placed the same way. Returns the environments as lists of members."""
        unit = units[index]
        carries = self.model != "none" and unit.first
        env_cap = self._env_cap()
        remaining = self._by_size(unit.items)
        envs, used, order = [], [], 0
        while remaining:
            name = "{}-{}".format(unit.name, _suffix(order))
            member, target, rest = None, None, remaining
            if envs:
                take = self._largest_fit(host, unit, remaining, cap, False, name) or 1
                ids, rest = self._spaced(remaining, take)
                member = self._new_member(host, units, index, order, name, ids, False)
                target = next((e for e in range(len(envs)) if env_cap - used[e] >= member.sized["hosts"]),
                              None)
            if target is None:
                take = self._largest_fit(host, unit, remaining, cap, carries, name) or 1
                ids, rest = self._spaced(remaining, take)
                member = self._new_member(host, units, index, order, name, ids, carries)
                envs.append([])
                used.append(0)
                target = len(envs) - 1
            envs[target].append(member)
            used[target] += member.sized["hosts"]
            remaining = rest
            order += 1
        return envs

    def _fill_clusters(self, host, units, index, cap, reserve):
        """Divide one unit's machines into clusters of at most cap hosts, each filled
        to the cap with machines spread evenly across the size-ordered pool. With
        reserve set, each cluster is filled so that it still fits the cap once it
        also holds the management appliances, so any of them can become its
        environment's management cluster. The clusters are sized without the
        appliances. Used for the sizer-made combined small-cluster group in the
        source layout."""
        unit = units[index]
        remaining = self._by_size(unit.items)
        members, order = [], 0
        while remaining:
            name = "{}-{}".format(unit.name, _suffix(order))
            take = self._largest_fit(host, unit, remaining, cap, reserve, name) or 1
            ids, remaining = self._spaced(remaining, take)
            members.append(self._new_member(host, units, index, order, name, ids, False))
            order += 1
        return members

    def _plan_pooled(self, host, units, index, cap):
        """Place one pooled unit on this host type: one cluster when all of its
        machines, with the management appliances, fit cap hosts; otherwise the
        clusters and environments from _fill_environments."""
        unit = units[index]
        whole = self._new_member(host, units, index, 0, unit.name, list(range(len(unit.items))),
                                 self.model != "none" and unit.first)
        if whole.sized["hosts"] <= cap or len(unit.items) < 2:
            return [[whole]]
        return self._fill_environments(host, units, index, cap)

    def _plan_source(self, host, units):
        """Place the source clusters on this host type, each kept whole, packed into
        EVS environments of at most maxHostsPerEnvironment hosts.

        Clusters are placed largest first by their host count without management
        appliances. A cluster joins the first open environment with room for all of
        its hosts; otherwise it opens a new environment as its management cluster,
        sized with the management appliances packed in as individual VMs, and the
        environment's room is measured after them. A source cluster is never
        divided. The sizer-made combined small-cluster group is divided into
        clusters of at most the environment maximum when, sized as an environment's
        management cluster, it needs more."""
        env_cap = self._env_cap()
        manages = self.model != "none"
        members = []
        for index, unit in enumerate(units):
            whole = self._new_member(host, units, index, 0, unit.name, list(range(len(unit.items))), False)
            if unit.combined and len(unit.items) > 1:
                as_lead = (self._size_group(host, unit, unit.items, unit.storage_tib, True, unit.name)["hosts"]
                           if manages else whole.sized["hosts"])
                if as_lead > env_cap:
                    members.extend(self._fill_clusters(host, units, index, env_cap, manages))
                    continue
            members.append(whole)
        envs, used = [], []
        for member in sorted(members, key=lambda m: m.sized["hosts"], reverse=True):
            target = next((e for e in range(len(envs)) if env_cap - used[e] >= member.sized["hosts"]), None)
            if target is None:
                if manages:
                    member.mgmt = True
                    member.sized = self._size_member(host, units, member)
                envs.append([])
                used.append(0)
                target = len(envs) - 1
            envs[target].append(member)
            used[target] += member.sized["hosts"]
        return envs

    def _oversized_vms(self, host, unit):
        """How many of the unit's machines cannot fit one host of this type: raw
        vCPU above the host's logical processors, or raw memory above its memory
        (DRAM times the memory-tiering factor in force for the unit)."""
        self._resolve_cluster_settings(unit.name)
        mem_fit_cap = host["dramGiB"] * self._tier_for(host)
        return sum(1 for it in unit.items if it[0] > host["logicalProcessors"] or it[1] > mem_fit_cap)

    def _over_cap(self, host, units, envs, cap):
        """{unit name: (hosts, by_appliances)} for each unit with a cluster above cap
        hosts on this host type: the largest such cluster's host count, and whether
        the management appliances are what take it over the cap (it fits without
        them). A cluster above the cap without the appliances reports that count."""
        worst = {}
        for env in envs:
            for member in env:
                if member.sized["hosts"] <= cap:
                    continue
                hosts, by_appliances = member.sized["hosts"], member.mgmt
                if member.mgmt:
                    workload_only = self._size_group(host, units[member.unit_index], member.items,
                                                     member.storage_tib, False, member.name)["hosts"]
                    if workload_only > cap:
                        hosts, by_appliances = workload_only, False
                name = units[member.unit_index].name
                if hosts > worst.get(name, (0, False))[0]:
                    worst[name] = (hosts, by_appliances)
        return worst

    def _over_cap_reason(self, name, host_type, hosts, by_appliances, cap, divisible):
        """The unsizeable reason for a cluster above its host maximum on one host
        type; by_appliances marks a cluster that fits without the management
        appliances and exceeds the maximum only once it hosts them, and divisible
        marks one the sizer may divide (a pooled cluster, or the combined
        small-cluster group)."""
        with_appliances = " once it also hosts the management appliances" if by_appliances else ""
        env_cap = self._env_cap()
        if not divisible:
            return ("Cluster '{}' needs {} hosts of {}{}, more than the {}-host Amazon EVS environment "
                    "maximum, and the source layout keeps each source cluster whole; choose a host type "
                    "that fits it within {} hosts, or run with --cluster-layout pooled."
                    .format(name, hosts, host_type, with_appliances, env_cap, env_cap))
        if cap < env_cap:
            return ("Cluster '{}' cannot be divided into clusters of at most {} hosts of {}: one cluster "
                    "needs {} hosts{}; raise --max-cluster-size (up to {}), or choose a host type with "
                    "more capacity.".format(name, cap, host_type, hosts, with_appliances, env_cap))
        return ("Cluster '{}' cannot be divided into clusters of at most {} hosts of {}: one cluster "
                "needs {} hosts{}; reduce the storage or workload of its largest virtual machine, or "
                "choose a host type with more capacity.".format(name, cap, host_type, hosts, with_appliances))

    def _placement_record(self, host, units, envs, cluster_cap):
        """The placement of every cluster on this host type for validate_placement.
        Each cluster is re-sized from its final list of machines, with the
        management appliances packed in on each environment's management cluster,
        so the check sees what the cluster really has to hold; each cluster also
        lists which of its unit's machines it holds."""
        raw = 0.0 if (host["diskless"] or self.storage_layout == "diskless") else host["rawVsanTiB"]
        environments = []
        for env in envs:
            rows = []
            for member in env:
                rows.append({
                    "name": member.name,
                    "unit": member.unit_index,
                    "vmIds": list(member.ids),
                    "hosts": member.sized["hosts"],
                    "verifiedHosts": self._size_member(host, units, member)["hosts"],
                    "minHosts": self._min_hosts(member.mgmt, raw),
                    "applianceVms": len(self._management_appliance_items(member.mgmt)[0]),
                    "workloadVms": len(member.items),
                })
            environments.append(rows)
        return {
            "hostType": host["id"],
            "environmentCap": self._env_cap(),
            "clusterCap": cluster_cap,
            "applianceVmsPerEnvironment": len(self._management_appliance_items(True)[0]),
            "units": [{"name": unit.name, "vms": len(unit.items)} for unit in units],
            "workloadVms": sum(len(unit.items) for unit in units),
            "environments": environments,
        }

    def _repair(self, host, units, envs, cluster_cap):
        """Correct a placement that failed validate_placement.

        Every cluster is re-sized from its final machines (with the appliances on a
        management cluster). Each environment is given exactly one management
        cluster when management is deployed; an environment without one makes its
        smallest cluster, the one with the most room under the cap, the management
        cluster. An environment above the host maximum moves its smallest clusters
        that do not hold management into the first environment with room, or into a
        new environment they lead as its management cluster; a divisible cluster
        (pooled, or the combined small-cluster group) that the appliances take over
        its cap is split, and the split-off part is placed again. A source cluster
        is never divided. Returns the corrected environments."""
        env_cap = self._env_cap()
        cap = cluster_cap if cluster_cap is not None else env_cap
        manages = self.model != "none"
        for env in envs:
            for member in env:
                member.sized = self._size_member(host, units, member)
        for env in envs:
            carriers = [m for m in env if m.mgmt]
            if manages and not carriers:
                lead = min(env, key=lambda m: m.sized["hosts"])
                lead.mgmt = True
                lead.sized = self._size_member(host, units, lead)
            for extra in (carriers[1:] if manages else carriers):
                extra.mgmt = False
                extra.sized = self._size_member(host, units, extra)
        queue = []
        for env in envs:
            while len(env) > 1 and sum(m.sized["hosts"] for m in env) > env_cap:
                spare = min((m for m in env if not m.mgmt), key=lambda m: m.sized["hosts"], default=None)
                if spare is None:
                    break
                env.remove(spare)
                queue.append(spare)
        envs = [env for env in envs if env]
        queue.sort(key=lambda m: m.sized["hosts"], reverse=True)
        while queue:
            member = queue.pop(0)
            target = next((env for env in envs
                           if env_cap - sum(m.sized["hosts"] for m in env) >= member.sized["hosts"]), None)
            if target is not None:
                target.append(member)
                continue
            unit = units[member.unit_index]
            member.mgmt = manages
            member.sized = self._size_member(host, units, member)
            divisible = cluster_cap is not None or unit.combined
            if divisible and member.sized["hosts"] > cap and len(member.ids) > 1:
                keep, rest = self._spaced(member.ids, len(member.ids) // 2)
                member.ids = keep
                member.items = [unit.items[i] for i in keep]
                member.storage_tib = self._group_storage(unit, member.items)
                member.sized = self._size_member(host, units, member)
                order = 1 + max(m.order for m in [member] + queue + [x for env in envs for x in env]
                                if m.unit_index == member.unit_index)
                queue.append(self._new_member(host, units, member.unit_index, order,
                                              "{}-{}".format(unit.name, _suffix(order)), rest, False))
            envs.append([member])
        return envs

    def _settle(self, host, units, envs, cluster_cap):
        """Check one host type's placement and, when the check finds a problem,
        correct it and check again, up to MAX_PLACEMENT_PASSES times. Returns the
        environments, the final record, its remaining problems (empty when the
        placement is correct), and the number of passes."""
        from .validate import validate_placement
        passes = 1
        record = self._placement_record(host, units, envs, cluster_cap)
        problems = validate_placement(record)
        while problems and passes < MAX_PLACEMENT_PASSES:
            envs = self._repair(host, units, envs, cluster_cap)
            passes += 1
            record = self._placement_record(host, units, envs, cluster_cap)
            problems = validate_placement(record)
        return envs, record, problems, passes

    def _unit_options(self, host, units, envs, cap_report):
        """{unit index: option} on this host type, from the placed clusters. A unit
        placed as one cluster reports that cluster; a unit divided into several
        reports their sum, with each cluster listed in childClusters."""
        by_unit = {}
        for env in envs:
            for member in env:
                by_unit.setdefault(member.unit_index, []).append(member)
        options = {}
        for index, members in by_unit.items():
            unit = units[index]
            option = {"hostType": host["id"]}
            if len(members) == 1 and members[0].name == unit.name:
                option.update(members[0].sized)
                option["clusterCount"] = 1
                option["maxClusterSizeHosts"] = cap_report
                options[index] = option
                continue
            members = sorted(members, key=lambda m: m.order)
            children = [{"name": m.name, "managementCluster": m.mgmt, **m.sized} for m in members]
            resources = self._sum_resources([c["resources"] for c in children])
            # The parent protection label and limiting resource both come from the
            # child with the most hosts (the dominant child). An automatic policy can
            # straddle the RAID-5/RAID-6 threshold, so children can differ; the exact
            # per-child values are in childClusters. vsanArchitecture is one host
            # type's, so it cannot differ across children.
            dominant = max(children, key=lambda c: c["hosts"])
            option.update({
                "hosts": sum(c["hosts"] for c in children),
                "active": sum(c["active"] for c in children),
                "reserved": sum(c["reserved"] for c in children),
                "faultTolerance": dominant["faultTolerance"],
                "vsanArchitecture": children[0]["vsanArchitecture"],
                "limitingResource": dominant["limitingResource"],
                "utilizationPct": self._utilization(resources),
                "resources": resources,
                "clusterCount": len(children),
                "maxClusterSizeHosts": cap_report,
                "childClusters": children,
            })
            options[index] = option
        return options

    def _sum_axis(self, axes, consumed_parts, reserved_parts):
        total = round(sum(a["total"] for a in axes), 2)
        consumed_value = round(sum(a["consumed"]["value"] for a in axes), 2)
        reserved_value = round(sum(a["reserved"]["value"] for a in axes), 2)
        free_value = round(total - consumed_value - reserved_value, 2)
        consumed = {"value": consumed_value, "pct": _pct(consumed_value, total)}
        for part in consumed_parts:
            consumed[part] = round(sum(a["consumed"][part] for a in axes), 2)
        reserved = {"value": reserved_value, "pct": _pct(reserved_value, total)}
        for part in reserved_parts:
            reserved[part] = round(sum(a["reserved"][part] for a in axes), 2)
        return {"total": total, "consumed": consumed, "reserved": reserved,
                "free": {"value": free_value, "pct": _pct(free_value, total)}}

    def _sum_resources(self, blocks):
        cores = self._sum_axis([b["cores"] for b in blocks],
                               ["workloads", "sddcAppliances"], ["headroom", "admissionControl"])
        memory = self._sum_axis([b["memoryTiB"] for b in blocks],
                                ["workloads", "sddcAppliances"], ["systemOverheads", "admissionControl"])
        storage_blocks = [b["storageTiB"] for b in blocks]
        if storage_blocks[0].get("external"):
            storage = {"external": True,
                       "externalRawTiB": round(sum(s.get("externalRawTiB", 0.0) for s in storage_blocks), 2),
                       "externalCapacityTiB": round(sum(s["externalCapacityTiB"] for s in storage_blocks), 2),
                       "efficiencyPct": round(self.ext_eff * 100),
                       "note": storage_blocks[0].get("note", "")}
        else:
            storage = self._sum_axis(storage_blocks, ["workloads", "sddcAppliances"],
                                     ["globalMetadata", "operationsReserve", "hostRebuildReserve"])
            # Carry any spilled external storage (local layout overflow) through the sum.
            ext_raw = sum(s.get("externalRawTiB", 0.0) for s in storage_blocks)
            if ext_raw > 0:
                storage["externalRawTiB"] = round(ext_raw, 2)
                storage["externalCapacityTiB"] = round(
                    sum(s.get("externalCapacityTiB", 0.0) for s in storage_blocks), 2)
                storage["efficiencyPct"] = round(self.ext_eff * 100)
        return {"cores": cores, "memoryTiB": memory, "storageTiB": storage}

    def _breakdown(self, host, n, cores_req, mem_req, vsan_data, external_data,
                   mgmt_vcpu, mgmt_mem, mgmt_data, raw):
        phys = host["physicalCores"]
        dram = host["dramGiB"]

        # Cores, in core-equivalent units (physical cores plus the multithreading allowance).
        c_total = round(phys * (1 + self.ht) * n)
        c_sddc = round(mgmt_vcpu)
        c_consumed = round(cores_req)
        c_work = c_consumed - c_sddc
        # The reserved host is counted at its net usable capacity, and headroom is
        # charged across all hosts, so the two do not overlap. The reserved host is
        # held back from cores and memory for vSphere HA; its disk still joins the
        # shared vSAN pool, so the storage axis reserves no host.
        c_admission = round((1 - self.head) * phys * (1 + self.ht) * self.reserved)
        c_headroom = round(self.head * phys * (1 + self.ht) * n)
        c_reserved = c_headroom + c_admission
        c_free = c_total - c_consumed - c_reserved
        cores = {
            "total": c_total,
            "consumed": {"value": c_consumed, "pct": _pct(c_consumed, c_total),
                         "workloads": c_work, "sddcAppliances": c_sddc},
            "reserved": {"value": c_reserved, "pct": _pct(c_reserved, c_total),
                         "headroom": c_headroom, "admissionControl": c_admission},
            "free": {"value": c_free, "pct": _pct(c_free, c_total)},
        }

        # Memory, in TiB.
        g = dram * self._tier_for(host)
        m_total = round(_tib(g * n), 2)
        m_sddc = round(_tib(mgmt_mem), 2)
        m_consumed = round(_tib(mem_req), 2)
        m_work = round(m_consumed - m_sddc, 2)
        m_system = round(_tib(self.sys_ovh * g * n), 2)
        # Net usable memory of the reserved host, held back for vSphere HA.
        m_admission = round(_tib((1 - self.sys_ovh) * g * self.reserved), 2)
        m_reserved = round(m_system + m_admission, 2)
        m_free = round(m_total - m_consumed - m_reserved, 2)
        memory = {
            "total": m_total,
            "consumed": {"value": m_consumed, "pct": _pct(m_consumed, m_total),
                         "workloads": m_work, "sddcAppliances": m_sddc},
            "reserved": {"value": m_reserved, "pct": _pct(m_reserved, m_total),
                         "systemOverheads": m_system, "admissionControl": m_admission},
            "free": {"value": m_free, "pct": _pct(m_free, m_total)},
        }

        # Storage, in TiB.
        if raw == 0:
            storage = {
                "external": True,
                "externalRawTiB": round(external_data, 2),
                "externalCapacityTiB": round(external_data * (1 - self.ext_eff), 2),
                "efficiencyPct": round(self.ext_eff * 100),
                "note": "All workload storage is placed on external storage. externalRawTiB is the "
                        "raw stored data; externalCapacityTiB is after the external storage "
                        "efficiency. It is not sized into hosts.",
            }
        else:
            multiplier, _ = self._multiplier(n)
            global_metadata, ops_reserve, host_rebuild, capped = self._storage_reserves(host, raw, n)
            # Consumed capacity includes the log-structured filesystem overhead,
            # applied on the stored data after compression and the protection
            # multiplier.
            lfs = 1.0 + self.lfs
            s_total = round(raw * n, 2)
            s_sddc = round(mgmt_data * multiplier * lfs / self.comp, 2)
            s_consumed = round(vsan_data * multiplier * lfs / self.comp, 2)
            s_work = round(s_consumed - s_sddc, 2)
            s_metadata = round(global_metadata, 2)
            s_ops = round(ops_reserve, 2)
            s_rebuild = round(host_rebuild, 2)
            # The reserved value is the global metadata plus the capped operations
            # and host rebuild reserve. The three parts are reported as computed;
            # on small clusters the cap binds, so their sum can exceed the value.
            s_reserved = round(global_metadata + capped, 2)
            s_free = round(s_total - s_consumed - s_reserved, 2)
            storage = {
                "total": s_total,
                "consumed": {"value": s_consumed, "pct": _pct(s_consumed, s_total),
                             "workloads": s_work, "sddcAppliances": s_sddc},
                "reserved": {"value": s_reserved, "pct": _pct(s_reserved, s_total),
                             "globalMetadata": s_metadata, "operationsReserve": s_ops,
                             "hostRebuildReserve": s_rebuild},
                "free": {"value": s_free, "pct": _pct(s_free, s_total)},
            }
            if external_data > 0:
                storage["externalRawTiB"] = round(external_data, 2)
                storage["externalCapacityTiB"] = round(external_data * (1 - self.ext_eff), 2)
                storage["efficiencyPct"] = round(self.ext_eff * 100)
        return {"cores": cores, "memoryTiB": memory, "storageTiB": storage}

    def _utilization(self, resources):
        def axis(name):
            block = resources[name]
            if block.get("external"):
                return None
            usable = block["total"] - block["reserved"]["value"]
            return round(100.0 * block["consumed"]["value"] / usable, 1) if usable > 0 else None
        return {"cpu": axis("cores"), "memory": axis("memoryTiB"), "storage": axis("storageTiB")}

    # Unit construction.

    def _selected_clusters(self, inventory):
        clusters = inventory.clusters
        if self._selected is not None:
            clusters = [c for c in clusters if c.name in self._selected]
        return clusters

    def _pool(self, clusters, name, first=None):
        """Combine several source clusters into one unit sized as a single cluster.

        first is whether the pooled unit carries the management footprint; it
        defaults to whether management is deployed. The source layout passes
        first=False, because there management is assigned per environment by bin
        packing, not by the unit's own flag."""
        if first is None:
            first = self.model != "none"
        vcpu = sum(c.vcpu for c in clusters)
        memory = sum(c.memory_gib for c in clusters)
        storage = sum(c.storage_tib for c in clusters)
        sized = sum(c.sized_vm_count for c in clusters)
        cores = sum((c.vcpu / c.measured_ratio) for c in clusters if c.measured_ratio > 0)
        blended = (vcpu / cores) if cores > 0 else 1.0
        items = [item for c in clusters for item in c.items]
        return Unit(name, vcpu, memory, storage, sized, blended, first, items)

    def _units(self, inventory, host_types):
        clusters = self._selected_clusters(inventory)
        if self.layout == "pooled":
            return [self._pool(clusters, "Cluster 1")]

        # In the source layout each source cluster is sized on its own, but the
        # management footprint is charged once per EVS environment, not once per
        # cluster. build_result bin packs the clusters into 32-host environments
        # per host type and marks each environment's management cluster, so units
        # are built management-free here (first=False) and the per-environment
        # assignment is applied when they are sized. A source cluster with no demand
        # (no sized machines and no storage, for example all powered off or only
        # vCLS agents) is dropped so it does not draw the minimum-size host floor; it
        # still appears in the input cluster listing.
        units = [Unit(c.name, c.vcpu, c.memory_gib, c.storage_tib, c.sized_vm_count,
                      c.measured_ratio, False, c.items)
                 for c in clusters if c.sized_vm_count > 0 or c.storage_tib > 0]
        return self._combine_tiny(units, host_types)

    def _combine_tiny(self, units, host_types):
        """Merge source clusters that fall below the minimum cluster size on every
        host type into one combined cluster, so a handful of tiny clusters do not
        each pay a reserved host and a minimum-size floor. Clusters whose own
        demand clears the minimum are left alone. The combined cluster then joins
        the per-host-type environment bin packing like any other. A merged cluster
        uses the environment-wide vSAN policy and memory tiering; any per-cluster
        overrides on the merged clusters do not carry."""
        if len(units) < 2 or not host_types:
            return units
        # A cluster the user configured with a per-cluster vSAN policy or memory
        # tiering is kept as its own environment, so the explicit setting is not
        # lost in a merge.
        overridden = set(self._policy_map) | set(self._tiering_set)
        saved = list(self._oversized)
        tiny, standalone = [], []
        for unit in units:
            if unit.name in overridden:
                standalone.append(unit)
                continue
            self._resolve_cluster_settings(unit.name)
            floored = all(
                self._size_one(host, unit.items, unit.storage_tib, unit.measured_ratio,
                               unit.first, unit.name)["_floored"]
                for host in host_types)
            (tiny if floored else standalone).append(unit)
        self._oversized = saved
        if len(tiny) < 2:
            return units
        # Record the source clusters folded into the combined unit so the output can
        # name them; the docs promise one cluster per source, and this merge is the
        # one exception.
        self._combined_clusters = [u.name for u in tiny]
        combined = self._pool(tiny, COMBINED, first=False)
        combined.combined = True
        return standalone + [combined]

    def _pooled_comparison(self, inventory, host_types):
        """Size the same virtual machines pooled, as a side by side comparison for
        the source layout: clusters of at most --max-cluster-size hosts, packed
        whole into environments, as the pooled layout places them. Returns None for
        the pooled layout or when fewer than two clusters are selected, where there
        is nothing to compare. It does not count toward the environment totals."""
        if self.layout != "source":
            return None
        clusters = self._selected_clusters(inventory)
        if len(clusters) < 2:
            return None
        saved = list(self._oversized)
        units = [self._pool(clusters, "Pooled (all selected clusters)")]
        cap = self._cluster_cap()
        # Apply the same filters as the headline options: drop a host type with a
        # machine larger than one of its hosts, or with a cluster above the cap, so
        # the comparison lists only types that can size it.
        options = []
        for host in host_types:
            if self._oversized_vms(host, units[0]):
                continue
            envs = self._plan_pooled(host, units, 0, cap)
            if self._over_cap(host, units, envs, cap):
                continue
            options.append(self._unit_options(host, units, envs, cap)[0])
        options.sort(key=lambda o: (o["hosts"], o["hostType"]))
        if self.max_options is not None:
            options = options[:self.max_options]
        # The pooled comparison reuses the per-cluster oversized machines already
        # reported for the source clusters, so discard what it collected here.
        self._oversized = saved
        return {"name": units[0].name, "managementCluster": bool(units[0].first), "options": options}

    def build_result(self, inventory):
        self._oversized = []
        self._missing_storage_names = (
            list(inventory.rows_missing_storage) if self.storage_layout != "diskless" else [])
        self._zero_compute_names = list(inventory.rows_zero_compute)
        self._combined_clusters = []
        self.placement = {}
        self._divided = []
        self._placement_summary = None
        available = set(self.config.region_instance_types(self.job["region"]))
        all_types = self.config.instance_types()
        host_types = [h for h in all_types if h["id"] in available]
        self._excluded_types = [h["id"] for h in all_types if h["id"] not in available]
        units = self._units(inventory, host_types)
        pooled = self.layout == "pooled"
        cluster_cap = self._cluster_cap()
        cap = cluster_cap if pooled else self._env_cap()

        # Place every unit on every host type. The pooled layout divides the pool
        # into clusters of at most --max-cluster-size hosts and packs them whole into
        # environments; the source layout keeps each source cluster whole and packs
        # the clusters into environments. Management is charged once per
        # environment, on its management cluster. For each host type that can size
        # the estate, the placement is checked and, when the check finds a problem,
        # corrected and checked again; a host type whose placement still fails is
        # reported unsizeable, with the problem, rather than failing the run.
        plans, too_big, over_cap, unplaced = {}, {}, {}, {}
        for host in host_types:
            hid = host["id"]
            saved = list(self._oversized)
            envs = (self._plan_pooled(host, units, 0, cluster_cap) if pooled
                    else self._plan_source(host, units))
            caps = self._over_cap(host, units, envs, cap)
            big = {}
            for unit in units:
                count = self._oversized_vms(host, unit)
                if count:
                    big[unit.name] = count
            if not big and not caps:
                envs, record, problems, passes = self._settle(host, units, envs, cluster_cap if pooled else None)
                self.placement[hid] = {"record": record, "problems": problems, "passes": passes}
                caps = self._over_cap(host, units, envs, cap)
                if problems and not caps:
                    unplaced[hid] = (passes, problems[0])
            # Planning, the cap check, and the placement check size many trial groups;
            # the oversized machines are recorded once per unit, so discard what the
            # trials collected.
            self._oversized = saved
            for name, count in big.items():
                self._oversized.append((name, hid, count))
            plans[hid], too_big[hid], over_cap[hid] = envs, big, caps
            offered = not big and not caps and hid not in unplaced
            if offered and not pooled and any(units[m.unit_index].combined and m.name != units[m.unit_index].name
                                              for env in envs for m in env):
                self._divided.append(hid)

        def unplaced_reason(hid):
            passes, problem = unplaced[hid]
            return ("The clusters could not be placed on {} within the host limits after {} placement "
                    "checks ({}); choose another host type.".format(hid, passes, problem))

        def capped_reason(unit, hid):
            if hid in unplaced:
                return unplaced_reason(hid)
            hosts, by_appliances = over_cap[hid][unit.name]
            return self._over_cap_reason(unit.name, hid, hosts, by_appliances, cap, pooled or unit.combined)

        options_by_host = {h["id"]: self._unit_options(h, units, plans[h["id"]], cap) for h in host_types}
        out_clusters = []
        for index, unit in enumerate(units):
            options = [(options_by_host[h["id"]][index], unit.name in too_big[h["id"]],
                        unit.name in over_cap[h["id"]] or h["id"] in unplaced) for h in host_types]
            ordered = sorted((o for o, big, capped in options if not big and not capped),
                             key=lambda o: (o["hosts"], o["hostType"]))
            if self.max_options is not None:
                ordered = ordered[:self.max_options]
            oversized_types = sorted(o["hostType"] for o, big, _capped in options if big)
            capped_types = sorted(o["hostType"] for o, big, capped in options if capped and not big)
            out_clusters.append({
                "name": unit.name,
                # Set from the recommended host type once it is known, below.
                "managementCluster": False,
                "options": ordered,
                # Host types this cluster cannot use: a VM larger than one host, or a
                # cluster above its host maximum. Sized here as None.
                "unsizeableOptions": [
                    {"hostType": h,
                     "reason": "A virtual machine in '{}' is larger than a single host; resize it "
                               "or choose a larger host type.".format(unit.name)}
                    for h in oversized_types]
                + [{"hostType": h, "reason": capped_reason(unit, h)} for h in capped_types],
            })

        solution_options = []
        for host in host_types:
            hid = host["id"]
            members = sorted((m for env in plans[hid] for m in env), key=lambda m: (m.unit_index, m.order))
            if too_big[hid] or over_cap[hid] or hid in unplaced or not members:
                continue
            storages = [m.sized["resources"]["storageTiB"] for m in members]
            hosts = sum(m.sized["hosts"] for m in members)
            solution_options.append({
                "hostType": hid,
                "totalHosts": hosts,
                "totalPhysicalCores": host["physicalCores"] * hosts,
                "totalClusters": len(members),
                "totalEnvironments": len(plans[hid]),
                "totalReservedHosts": sum(m.sized["reserved"] for m in members),
                "totalExternalRawTiB": round(sum(s.get("externalRawTiB", 0.0) for s in storages), 2),
                "totalExternalTiB": round(sum(s.get("externalCapacityTiB", 0.0) for s in storages), 2),
                "perCluster": [{"name": m.name, "hosts": m.sized["hosts"]} for m in members],
            })
        solution_options.sort(key=lambda e: (e["totalHosts"], e["hostType"]))
        # Host types that cannot size the estate: a cluster holds a VM larger than one
        # host of that type, a cluster is above its host maximum, or the placement did
        # not pass its check. Listed separately; they carry no host count.
        by_name = {u.name: u for u in units}
        unsizeable_options = []
        for host in host_types:
            hid = host["id"]
            if too_big[hid]:
                unsizeable_options.append({
                    "hostType": hid,
                    "reason": "A virtual machine in cluster(s): {} is larger than a single host; "
                              "resize the virtual machine(s) or choose a larger host type."
                              .format(", ".join(sorted(too_big[hid])))})
            elif over_cap[hid]:
                unsizeable_options.append({
                    "hostType": hid,
                    "reason": " ".join(capped_reason(by_name[name], hid) for name in sorted(over_cap[hid]))})
            elif hid in unplaced:
                unsizeable_options.append({"hostType": hid, "reason": unplaced_reason(hid)})
        fewest = solution_options[0] if solution_options else None
        tied = ([e["hostType"] for e in solution_options
                 if e["totalHosts"] == fewest["totalHosts"] and e["hostType"] != fewest["hostType"]]
                if fewest else [])

        # Flag each cluster as a management cluster from the recommended
        # (fewest-host) host type, so the per-cluster view matches the headline
        # solution's environment layout, and summarize that placement for the notes.
        if fewest:
            envs = plans[fewest["hostType"]]
            carriers = {m.unit_index for env in envs for m in env if m.mgmt}
            for index, out_cluster in enumerate(out_clusters):
                out_cluster["managementCluster"] = index in carriers
            appliance_vms = sum(len(self._management_appliance_items(m.mgmt)[0]) for env in envs for m in env)
            self._placement_summary = (fewest["hostType"], sum(len(u.items) for u in units), appliance_vms, len(envs),
                                       self.placement[fewest["hostType"]]["passes"])
        else:
            for index, out_cluster in enumerate(out_clusters):
                out_cluster["managementCluster"] = bool(units[index].first)

        # The sized and excluded counts describe what was sized: when --cluster
        # selects a subset, they cover only the selected clusters, not the whole
        # export. The filter is recorded in cliInput so the run reproduces.
        selected = self._selected_clusters(inventory)
        sized = sum(c.sized_vm_count for c in selected)
        raw = (sum(c.vm_count for c in selected)
               if self._selected is not None else inventory.raw_vm_count)
        pooled_comparison = self._pooled_comparison(inventory, host_types)

        # The host catalog is reference data about the instance types, so it lives
        # in assumptions alongside the other inputs, not in the sizing output.
        assumptions = self._assumptions_block(units)
        assumptions["hostCatalog"] = {
            h["id"]: {
                "physicalCores": h["physicalCores"],
                "logicalProcessors": h["logicalProcessors"],
                "dramTiB": round(_tib(h["dramGiB"]), 2),
                "rawVsanTiB": h["rawVsanTiB"],
            } for h in host_types
        }

        result = {
            "version": __version__,
            "job": {
                "region": self.job["region"],
                "vcfVersion": self.job["vcfVersion"],
                "clusterLayout": self.layout,
                "status": "OPTIONS" if solution_options else "BLOCKED",
            },
            "input": self._input_block(inventory),
            "assumptions": assumptions,
            "output": {
                "sizedVmCount": sized,
                "excludedVmCount": raw - sized,
                "excludedReason": self._excluded_reason(),
                "fewest": ({
                    "hostType": fewest["hostType"],
                    "tiedWith": tied,
                    "totalHosts": fewest["totalHosts"],
                    "totalPhysicalCores": fewest["totalPhysicalCores"],
                } if fewest else None),
                "clusters": out_clusters,
                "solutionOptions": solution_options,
                "unsizeableOptions": unsizeable_options,
            },
        }
        if pooled_comparison is not None:
            result["output"]["pooledComparison"] = pooled_comparison
        return result

    def _input_block(self, inventory):
        # When --cluster selects a subset, the input block describes only the
        # selected clusters, so rawVmCount and the per-cluster list match the sized
        # and excluded counts. The filter is recorded in cliInput.selectedClusters.
        clusters = self._selected_clusters(inventory)
        raw = (sum(c.vm_count for c in clusters)
               if self._selected is not None else inventory.raw_vm_count)
        return {
            "source": {
                "fileName": inventory.file_name,
                "format": inventory.format,
            },
            "rawVmCount": raw,
            "clusters": [
                {
                    "name": c.name,
                    "vmCount": c.vm_count,
                    "poweredOnVmCount": c.powered_on_vm_count,
                    "vcpu": c.vcpu,
                    "memoryTiB": round(_tib(c.memory_gib), 2),
                    "storageTiB": round(c.storage_tib, 2),
                    "measuredCpuOvercommit": c.measured_text,
                }
                for c in clusters
            ],
        }

    def _excluded_reason(self):
        if self.cli["includeInactive"]:
            return "template virtual machines, which are counted for storage only"
        return ("powered-off or suspended virtual machines, and templates; templates are "
                "counted for storage only")

    def _assumptions_block(self, units):
        cli = dict(self.cli)
        constants = {k: v for k, v in self.config.constants.items() if k != "_comment"}
        return {
            "cliInput": {
                "managementDeploymentModel": cli["managementDeploymentModel"],
                "vcfDeploymentSize": cli["vcfDeploymentSize"],
                "managementCluster": cli["managementCluster"],
                "includeInactive": cli["includeInactive"],
                "cpuOvercommit": cli["cpuOvercommit"],
                "memoryOvercommit": cli["memoryOvercommit"],
                "diskOvercommit": cli["diskOvercommit"],
                "storageLayout": cli["storageLayout"],
                "externalSharePct": cli["externalSharePct"],
                "vsanStoragePolicy": cli["vsanStoragePolicy"],
                "memoryTiering": cli["memoryTiering"],
                "maxClusterSize": cli["maxClusterSize"],
                "maxOptions": cli["maxOptions"],
                # The cluster filter and per-cluster overrides, recorded so a
                # filtered or per-cluster run reproduces from its own JSON.
                "selectedClusters": cli.get("_selectedClusters"),
                "vsanStoragePolicyByCluster": dict(cli.get("_policyByCluster") or {}),
                "memoryTieringClusters": list(cli.get("_tieringClusters") or []),
            },
            "constants": constants,
            "notes": self._notes(units),
        }

    def _notes(self, units):
        notes = []
        if self.model == "none":
            notes.append("No management appliance footprint is added, because the management "
                         "deployment model is none.")
        else:
            appliances = self.config.management_appliances(self.vcf_version, self.model, self.size)
            if appliances:
                summary = ", ".join("{} x{}".format(a["name"], a["nodes"]) for a in appliances)
                notes.append("At the {} {} deployment, VCF {} places these management appliances as "
                             "individual VMs on each environment's management cluster: {}."
                             .format(self.model, self.size, self.vcf_version, summary))
            notes.append("Each EVS environment's management appliances are placed on one cluster in that "
                         "environment, its management cluster, as individual VMs, each charged at full "
                         "reservation (no overcommit or utilization factor) and bin packed together with "
                         "that cluster's workload VMs. Management is charged once per environment rather "
                         "than once per cluster.")
        notes.append("vSphere HA admission control reserves {} host per cluster so workloads can "
                     "fail over; its CPU and memory are excluded from the usable cores and memory. "
                     "Its disk still contributes to the shared vSAN pool, so storage is sized across "
                     "all hosts.".format(self.reserved))
        if self._excluded_types:
            notes.append("Instance types not offered in {} are excluded from the options: {}."
                         .format(self.job["region"], ", ".join(self._excluded_types)))
        if self.policy == "auto":
            notes.append("The vSAN storage policy is automatic: clusters below {} hosts use "
                         "FTT:1 RAID:5 (adaptive: a 2+1 stripe on 5 hosts or fewer, a 4+1 stripe "
                         "above that), and clusters at or above it use FTT:2 RAID:6."
                         .format(self.auto_threshold))
        else:
            fault = self.config.vsan_policies()["values"][self.policy]["faultTolerance"]
            notes.append("The vSAN storage policy is fixed at {}.".format(fault))
        if self._policy_map:
            parts = []
            for name in sorted(self._policy_map):
                key = self._policy_map[name]
                if key == "auto":
                    parts.append("{} is automatic".format(name))
                else:
                    fault = self.config.vsan_policies()["values"][key]["faultTolerance"]
                    parts.append("{} uses {}".format(name, fault))
            notes.append("Per-cluster vSAN storage policy overrides: {}.".format("; ".join(parts)))
        notes.append("Minimum cluster size is {} hosts for a management cluster under high availability "
                     "management (with vSAN or external storage); every other cluster needs {} hosts "
                     "with vSAN or {} without vSAN."
                     .format(self.min_hosts["haWithVsan"], self.min_hosts["simpleWithVsan"],
                             self.min_hosts["simpleNoVsan"]))
        notes.append("Host counts come from bin packing the virtual machines onto hosts by cores and "
                     "memory, with a maximum of {} virtual machines per host.".format(self.max_vms))
        util = self.config.constants["cpuUtilizationPct"]
        if self.cpu_measured:
            notes.append("CPU overcommit is measured from the inventory; the {}% CPU utilization "
                         "factor is applied.".format(util))
        else:
            notes.append("CPU overcommit is planned at {}; the {}% CPU utilization factor is applied."
                         .format(_ratio_text(self.cpu_ratio), util))
        if self.overcommit_fallback:
            notes.append("CPU overcommit was requested as measured, but the inventory had no vHost "
                         "host core counts to measure from, so the sizing used the default planning "
                         "ratio of {} instead.".format(_ratio_text(self.cpu_ratio)))
        if self.storage_layout == "diskless":
            notes.append("The storage layout is diskless: all workload storage is placed on external "
                         "storage and sized after the external storage efficiency.")
        elif self.storage_layout == "local":
            notes.append("The storage layout is local: all workload storage is kept on vSAN, and "
                         "hosts are added until it fits; no external storage is used.")
        elif self.external_share is not None:
            notes.append("The storage layout is supplemental: {:.0f}% of workload storage is placed "
                         "on external storage and the rest is kept on vSAN, with hosts added to fit "
                         "the vSAN share.".format(self.external_share * 100))
        else:
            notes.append("In the default supplemental layout each option fills vSAN to its usable "
                         "capacity and reports any workload storage that does not fit as external "
                         "storage (externalRawTiB, and externalCapacityTiB after the external storage "
                         "efficiency); the overflow is not sized into more hosts. Diskless host types "
                         "place all workload storage on external storage.")
            notes.append("By default, storage beyond the vSAN pool is placed on external storage "
                         "(FSx for NetApp ONTAP) rather than adding hosts. If you need all storage on "
                         "vSAN, where hosts are added until everything fits, run with "
                         "--storage-layout local. To move a fixed share to external storage, add "
                         "--external-share.")
        tier_drives = self.config.memory_tiering().get("tierDrives", 0)
        if self.tiering_on:
            notes.append("Memory tiering is on for all clusters: usable memory per host is "
                         "multiplied by {} on local-NVMe host types, and each tiering host gives up "
                         "{} NVMe drive(s) to the tier, reducing its vSAN capacity to the remaining "
                         "drives; the diskless r7i types have no NVMe to tier and keep their raw DRAM."
                         .format(self._tier_full, tier_drives))
        elif self._tiering_set:
            notes.append("Memory tiering is on for {}: usable memory per host is multiplied by {} "
                         "on local-NVMe host types, and each tiering host gives up {} NVMe drive(s) "
                         "to the tier, reducing its vSAN capacity to the remaining drives; the "
                         "diskless r7i types are not tiered."
                         .format(", ".join(sorted(self._tiering_set)), self._tier_full, tier_drives))
        env_cap = self._env_cap()
        if self.layout == "pooled":
            cap = self._cluster_cap()
            notes.append("The virtual machines are packed into clusters of at most {} hosts "
                         "(--max-cluster-size), each filled before the next is opened and each reserving "
                         "one host for HA (N+1). The clusters are packed whole into EVS environments of at "
                         "most {} hosts.{}"
                         .format(cap, env_cap,
                                 "" if self.model == "none" else
                                 " Each environment's management cluster holds the management appliances "
                                 "within the same {}-host limit.".format(cap)))
        else:
            notes.append("Each source cluster is kept whole and packed into EVS environments of at most {} "
                         "hosts, largest first; a cluster that does not fit an open environment opens a new "
                         "one. A source cluster that needs more than {} hosts of a host type cannot be sized "
                         "on that type.".format(env_cap, env_cap))
            if self._divided:
                notes.append("The combined small-cluster group needs more than {} hosts of {}, so on those "
                             "types it is divided into clusters of at most {} hosts; source clusters "
                             "themselves are never divided."
                             .format(env_cap, ", ".join(self._divided), env_cap))
        if self._placement_summary:
            host_type, workload, appliance, environments, passes = self._placement_summary
            placed = ("{} workload VMs and {} management appliance VMs ({} per environment)"
                      .format(workload, appliance, appliance // environments if environments else 0)
                      if appliance else "{} workload VMs".format(workload))
            notes.append("Every cluster of the recommended {} option was re-packed with its final virtual "
                         "machines and holds them within its host count: {} across {} environment(s), each "
                         "at or under {} hosts.{}"
                         .format(host_type, placed, environments, env_cap,
                                 "" if passes == 1 else
                                 " The placement was corrected and re-checked {} time(s) before it held."
                                 .format(passes - 1)))
        by_cluster = {}
        for name, host_type, count in self._oversized:
            by_cluster.setdefault(name, set()).add(host_type)
        for name, host_set in by_cluster.items():
            notes.append("In cluster '{}', a virtual machine is larger than a single host of: {}. "
                         "Those host types cannot size this cluster (listed under unsizeableOptions); "
                         "resize the virtual machine or choose a larger host type."
                         .format(name, ", ".join(sorted(host_set))))
        if self._missing_storage_names:
            names = self._missing_storage_names
            shown = ", ".join(names[:10])
            more = " (and {} more)".format(len(names) - 10) if len(names) > 10 else ""
            notes.append("{} virtual machine(s) have no usable storage value (In Use and Provisioned "
                         "both blank) and were sized with no storage: {}{}. Their vSAN capacity is "
                         "undercounted; add their storage to the export to size it."
                         .format(len(names), shown, more))
        if self._zero_compute_names:
            names = self._zero_compute_names
            shown = ", ".join(names[:10])
            more = " (and {} more)".format(len(names) - 10) if len(names) > 10 else ""
            notes.append("{} virtual machine(s) have no usable CPU or memory (blank or zero) and were "
                         "excluded from sizing: {}{}.".format(len(names), shown, more))
        if self._combined_clusters:
            notes.append("These source clusters each fall below the minimum cluster size on every host "
                         "type, so they are sized as one combined cluster named 'Combined small "
                         "clusters' rather than each paying a reserved host and the minimum-size floor: "
                         "{}.".format(", ".join(self._combined_clusters)))
        return notes
