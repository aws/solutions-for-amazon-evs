"""Serializes and renders the sizing result.

The full result is always written to a JSON file. For the terminal, the result
is rendered as a compact table: the solution options, fewest hosts first, with
the fewest option marked. The input file is never touched.
"""

import json
import os


def render(result):
    """Return the result as a JSON string with a trailing newline."""
    return json.dumps(result, indent=2) + "\n"


def write_result(result, out_path):
    directory = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(directory, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(render(result))
    return out_path


# ASCII-art wordmark ("AMAZON EVS"), plain ASCII by policy. The box border is drawn
# here in plain ASCII (the sizer has no rich dependency; its runtime stays pure
# Python). Side text sits on art rows 1, 2, and 4, as in the original banner.
_BANNER_ART = [
    r"    _       __  __       _       _____    ___     _   _          _____   __     __   ____  ",
    r"   / \     |  \/  |     / \     |__  /   / _ \   | \ | |        | ____|  \ \   / /  / ___| ",
    r"  / _ \    | |\/| |    / _ \      / /   | | | |  |  \| |        |  _|     \ \ / /   \___ \ ",
    r" / ___ \   | |  | |   / ___ \    / /_   | |_| |  | |\  |        | |___     \ V /     ___) |",
    r"/_/   \_\  |_|  |_|  /_/   \_\  /____|   \___/   |_| \_|        |_____|     \_/     |____/ ",
]


def _banner(version, status):
    """A plain-ASCII AMAZON EVS wordmark in a box, with the version and status."""
    art_w = max(len(line) for line in _BANNER_ART)
    side = {1: "Amazon Elastic VMware Service", 2: "Sizer {}".format(version), 4: str(status)}
    rows = [(line.ljust(art_w) + ("   " + side[i] if i in side else "")).rstrip()
            for i, line in enumerate(_BANNER_ART)]
    inner = max(len(row) for row in rows)
    border = "+" + "-" * (inner + 2) + "+"
    return [border] + ["| " + row.ljust(inner) + " |" for row in rows] + [border]


def _table(headers, rows, right_align):
    """Format a plain-ASCII table. right_align is a set of column indexes."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt(cells):
        out = []
        for i, cell in enumerate(cells):
            out.append(cell.rjust(widths[i]) if i in right_align else cell.ljust(widths[i]))
        return "  ".join(out).rstrip()

    lines = [fmt(headers)]
    lines.append("  ".join("-" * w for w in widths))
    for row in rows:
        lines.append(fmt(row))
    return lines


def render_table(result):
    """Return a human-readable table of the solution options, fewest first."""
    job = result["job"]
    out = result["output"]
    options = out["solutionOptions"]
    fewest = out["fewest"]

    lines = _banner(result["version"], job["status"])
    lines.append("Layout {}, VCF {}, Region {}, {} sized virtual machines."
                 .format(job["clusterLayout"], job["vcfVersion"], job["region"], out["sizedVmCount"]))
    if out.get("excludedVmCount"):
        lines.append("{} virtual machine(s) excluded: {}"
                     .format(out["excludedVmCount"], out["excludedReason"]))
    lines.append("")
    lines.append("Solution options (fewest hosts first):")

    if not options:
        lines.append("  None. No Amazon EVS host type can size this estate (see the reasons below).")
    else:
        show_ext = any(option.get("totalExternalTiB") for option in options)
        headers = ["", "HOST TYPE", "HOSTS", "CLUSTERS", "ENVS", "RESERVED", "PHYS CORES"]
        if show_ext:
            headers.append("EXT DISK TiB")
        right_align = {2, 3, 4, 5, 6}
        if show_ext:
            right_align.add(7)
        rows = []
        for option in options:
            marker = ">" if option["hostType"] == fewest["hostType"] else ""
            row = [marker, option["hostType"], str(option["totalHosts"]),
                   str(option["totalClusters"]), str(option.get("totalEnvironments", "")),
                   str(option["totalReservedHosts"]), str(option["totalPhysicalCores"])]
            if show_ext:
                ext = option.get("totalExternalTiB") or 0
                if not ext:
                    cell = "-"
                else:
                    cell = "{:.1f}".format(ext)
                    # A nonzero amount that rounds below 0.1 TiB shows as "<0.1" so a
                    # real external requirement is never displayed as "0.0".
                    if cell == "0.0":
                        cell = "<0.1"
                row.append(cell)
            rows.append(row)
        lines.extend("  " + line for line in _table(headers, rows, right_align=right_align))

        note = "> marks the fewest-host option"
        if fewest["tiedWith"]:
            note += ", tied with " + ", ".join(fewest["tiedWith"])
        lines.append("  " + note + ".")
        if show_ext:
            lines.append("  EXT DISK TiB is external storage needed after the external-storage "
                         "efficiency; see externalRawTiB in the JSON for the raw amount.")
        cli_input = result["assumptions"]["cliInput"]
        if cli_input["storageLayout"] == "supplemental" and cli_input["externalSharePct"] is None:
            lines.append("  Note: by default (supplemental), storage beyond the vSAN pool goes to "
                         "external storage (FSx for NetApp ONTAP) rather than adding hosts. If you need "
                         "all storage on vSAN, run with: --storage-layout local.")

    unsizeable = out.get("unsizeableOptions") or []
    if unsizeable:
        lines.append("")
        lines.append("Cannot be sized on these host types:")
        grouped = {}
        for entry in unsizeable:
            grouped.setdefault(entry["reason"], []).append(entry["hostType"])
        for reason, types in grouped.items():
            lines.append("  {} - {}".format(", ".join(types), reason))

    if options:
        lead = options[0]
        if len(lead["perCluster"]) > 1:
            lines.append("")
            lines.append("Fewest option {} by cluster:".format(lead["hostType"]))
            for cluster in lead["perCluster"]:
                lines.append("  {}: {} hosts".format(cluster["name"], cluster["hosts"]))

    pooled = out.get("pooledComparison")
    if pooled and pooled.get("options"):
        best = min(pooled["options"], key=lambda o: o["hosts"])
        lines.append("")
        lines.append("Pooled comparison: the same estate pooled needs {} hosts on {}."
                     .format(best["hosts"], best["hostType"]))

    return "\n".join(lines) + "\n"
