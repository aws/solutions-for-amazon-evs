"""Command-line entry point.

Reads an RVTools export and writes the sizing as JSON. Only the inputs a
customer is allowed to change are exposed as flags; every other value comes from
the config files. A flag passed here takes precedence over its config default.
"""

import argparse
import os
import sys
from datetime import datetime

from . import __version__
from .config import Config, UserConfigError, apply_user_defaults
from .engine import Engine, parse_ratio
from .output import render_table, write_result
from .rvtools import InventoryError, read_rvtools, validate_rvtools
from .validate import validate_sizing


class _ErrorParser(argparse.ArgumentParser):
    """Report input errors as a single clean, colored line instead of dumping the
    full usage block, which is long and buries the message. `--help` still shows
    the usage. Color is used only on a terminal and is suppressed when NO_COLOR is
    set or output is piped."""

    def error(self, message):
        line = "{}: error: {}".format(self.prog, message)
        if sys.stderr.isatty() and not os.environ.get("NO_COLOR"):
            line = "\033[31m{}\033[0m".format(line)  # red
        print(line, file=sys.stderr)
        self.exit(2)


def build_parser(config):
    parser = _ErrorParser(
        prog="evs-sizer",
        description="Size an Amazon EVS environment from an RVTools export.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("inventory", help="Path to the RVTools export (.xlsx).")
    parser.add_argument("-o", "--output", default=None,
                        help="Write the full JSON result to FILE. Without it, write it to a timestamped "
                             "evs-sizing-<timestamp>.json in the current directory.")
    parser.add_argument("--version", action="version", version="evs-sizer {}".format(__version__))

    d = config.default_for  # resolved defaults from cli-defaults.json, shown in help

    parser.add_argument("--region", default=None, metavar="REGION",
                        help="AWS Region. Must be a cataloged Region: "
                             + ", ".join(config.regions())
                             + ". Default: {}.".format(d("region")))
    parser.add_argument("--vcf-version", default=None, choices=config.vcf_versions(),
                        help="VCF version to size for. One of: " + ", ".join(config.vcf_versions())
                             + ". Default: {}.".format(d("vcfVersion")))
    parser.add_argument("--cluster-layout", default=None, choices=["pooled", "source"],
                        help="pooled packs all virtual machines into clusters of at most "
                             "--max-cluster-size hosts; source keeps each source cluster whole. Both "
                             "pack whole clusters into 32-host EVS environments. Default: {}."
                             .format(d("clusterLayout")))
    parser.add_argument("--cluster", action="append", default=None, metavar="NAME",
                        help="Only size this cluster; repeat for several. Default: all clusters.")
    parser.add_argument("--management-deployment-model", default=None, choices=["none", "simple", "ha"],
                        help="Management appliance node count. Default: {}.".format(d("managementDeploymentModel")))
    parser.add_argument("--vcf-deployment-size", default=None, choices=["small", "medium", "large"],
                        help="Management appliance size. Default: {}.".format(d("vcfDeploymentSize")))
    parser.add_argument("--management-cluster", default=None, metavar="NAME",
                        help="Recorded for reference. The source layout chooses each environment's "
                             "management cluster by bin-packing clusters into 32-host environments.")
    parser.add_argument("--include-inactive", action="store_const", const=True, default=None,
                        help="Size powered-off and suspended virtual machines as well. Default: off.")
    parser.add_argument("--cpu-overcommit", default=None, metavar="RATIO",
                        help="measured, or a planning ratio such as 4:1. Default: {}.".format(d("cpuOvercommit")))
    parser.add_argument("--memory-overcommit", default=None, metavar="RATIO",
                        help="Virtual to physical memory ratio, e.g. 1.25:1. Default: {}.".format(d("memoryOvercommit")))
    parser.add_argument("--disk-overcommit", default=None, metavar="RATIO",
                        help="Consumed-disk to physical-storage ratio, e.g. 2:1. Default: {}.".format(d("diskOvercommit")))
    parser.add_argument("--storage-layout", default=None, choices=["local", "supplemental", "diskless"],
                        help="Where workload storage is placed. supplemental: vSAN is primary and "
                             "capacity beyond the vSAN pool goes to external storage. local: all storage "
                             "on vSAN. diskless: all storage external. Default: {}.".format(d("storageLayout")))
    parser.add_argument("--external-share", default=None, type=float, metavar="PCT",
                        help="Percent of workload storage placed on external storage (supplemental "
                             "layout only). Omit to let capacity beyond the vSAN pool spill to "
                             "external storage; 0 keeps everything on vSAN (same as local). Default: none.")
    parser.add_argument("--vsan-storage-policy", action="append", default=None, metavar="[NAME=]POLICY",
                        help="vSAN protection scheme: auto, ftt1-raid1, ftt1-raid5, ftt2-raid1, or "
                             "ftt2-raid6. Prefix with a cluster name as NAME=POLICY to set it for one "
                             "cluster; without a prefix, or as all=POLICY, it applies to every cluster. "
                             "Repeat for several clusters (per-cluster form is source layout only). "
                             "Default: {}.".format(d("vsanStoragePolicy")))
    parser.add_argument("--memory-tiering", action="append", default=None, metavar="all|off|NAME",
                        help="Memory tiering is off by default. Pass all (or on) to turn it on "
                             "everywhere, or a cluster name to tier only that cluster. Repeat for several "
                             "clusters (per-cluster form is source layout only). Default: {}.".format(d("memoryTiering")))
    parser.add_argument("--max-cluster-size", default=None, type=int, metavar="HOSTS",
                        help="Pooled layout only: the most hosts per cluster. The virtual machines are "
                             "packed into clusters of at most this many hosts, each with its own reserved "
                             "host, and the clusters are packed whole into EVS environments of at most "
                             "32 hosts. Not accepted with --cluster-layout source, which keeps each source "
                             "cluster whole. Default: {}.".format(d("maxClusterSize")))
    parser.add_argument("--max-options", default=None, type=int, metavar="N",
                        help="Maximum instance-type options returned per cluster. Default: all.")
    return parser


VSAN_POLICIES = ["auto", "ftt1-raid1", "ftt1-raid5", "ftt2-raid1", "ftt2-raid6"]


def _overrides(args, policy_override, tiering_override):
    return {
        "region": args.region,
        "vcfVersion": args.vcf_version,
        "clusterLayout": args.cluster_layout,
        "managementDeploymentModel": args.management_deployment_model,
        "vcfDeploymentSize": args.vcf_deployment_size,
        "managementCluster": args.management_cluster,
        "includeInactive": args.include_inactive,
        "cpuOvercommit": args.cpu_overcommit,
        "memoryOvercommit": args.memory_overcommit,
        "diskOvercommit": args.disk_overcommit,
        "storageLayout": args.storage_layout,
        "externalSharePct": args.external_share,
        "vsanStoragePolicy": policy_override,
        "memoryTiering": tiering_override,
        "maxClusterSize": args.max_cluster_size,
        "maxOptions": args.max_options,
    }


def _parse_cluster_policies(entries, parser):
    """Parse --vsan-storage-policy into an environment-wide value and a per-cluster
    map. A bare POLICY or all=POLICY sets the environment-wide value; NAME=POLICY
    sets one cluster. Returns (environment_wide_or_None, {cluster: policy})."""
    if not entries:
        return None, {}
    environment_wide, by_cluster = None, {}
    for raw in entries:
        if "=" in raw:
            name, _, policy = raw.partition("=")
            name, policy = name.strip(), policy.strip()
        else:
            name, policy = None, raw.strip()
        if policy not in VSAN_POLICIES:
            parser.error("--vsan-storage-policy '{}' is not a valid scheme; choose from {}."
                         .format(policy, ", ".join(VSAN_POLICIES)))
        if name is None or name.lower() == "all":
            environment_wide = policy
        else:
            by_cluster[name] = policy
    return environment_wide, by_cluster


def _parse_tiering(entries):
    """Parse --memory-tiering into an environment-wide flag and a per-cluster set.
    all (or on) turns tiering on everywhere; off turns it off; any other token is a
    cluster name. Returns (True/False/None, {cluster names})."""
    if not entries:
        return None, set()
    environment_wide, clusters = None, set()
    for raw in entries:
        token = raw.strip()
        if token.lower() in ("all", "on"):
            environment_wide = True
        elif token.lower() == "off":
            environment_wide = False
        else:
            clusters.add(token)
    return environment_wide, clusters


def _validate(config, job, cli, parser):
    region = job["region"]
    if region is not None and region not in config.regions():
        parser.error("--region '{}' is not a cataloged EVS Region.".format(region))

    env_cap = config.constants["maxHostsPerEnvironment"]
    if cli["maxClusterSize"] < 1:
        parser.error("--max-cluster-size must be 1 or more.")
    if cli["maxClusterSize"] > env_cap:
        parser.error(
            "--max-cluster-size {n} exceeds the Amazon EVS maximum of {cap} hosts per environment. "
            "An EVS environment holds at most {cap} hosts, so a cluster cannot be larger than {cap}. "
            "Re-run with --max-cluster-size {cap} or lower, or omit it to use the default of {default}."
            .format(n=cli["maxClusterSize"], cap=env_cap, default=config.default_for("maxClusterSize")))
    # A --max-cluster-size below the minimum cluster size for the management model
    # means a vSAN cluster cannot fit it (the host floor exceeds the cap), so those
    # host types would be reported unsizeable. Warn up front rather than letting that
    # surface only as an unsizeable result. The source layout does not use it.
    min_hosts = config.constants["minHostsPerCluster"]
    vsan_floor = min_hosts["haWithVsan"] if cli["managementDeploymentModel"] == "ha" else min_hosts["simpleWithVsan"]
    size = cli["maxClusterSize"]
    if job["clusterLayout"] == "pooled" and size < vsan_floor:
        if cli["managementDeploymentModel"] == "ha":
            print("Warning: --max-cluster-size {} is below the {}-host minimum of a high availability "
                  "management cluster, which applies with vSAN and external storage alike, so no host "
                  "type can size the estate. Use --max-cluster-size {} or more."
                  .format(size, vsan_floor, vsan_floor), file=sys.stderr)
        elif size < min_hosts["simpleNoVsan"]:
            print("Warning: --max-cluster-size {} is below the {}-host minimum of a cluster without "
                  "vSAN, so no host type can size the estate. Use --max-cluster-size {} or more."
                  .format(size, min_hosts["simpleNoVsan"], vsan_floor), file=sys.stderr)
        else:
            print("Warning: --max-cluster-size {} is below the {}-host minimum of a vSAN cluster, so "
                  "vSAN host types will be reported unsizeable; diskless (external storage) host types "
                  "can still size in clusters of {} hosts. Use --max-cluster-size {} or more to size "
                  "vSAN host types.".format(size, vsan_floor, size, vsan_floor), file=sys.stderr)

    if cli["maxOptions"] is not None and cli["maxOptions"] < 1:
        parser.error("--max-options must be 1 or more.")

    if cli["managementDeploymentModel"] == "simple" and cli["vcfDeploymentSize"] != "small":
        parser.error("--management-deployment-model simple is deployed only at the small size; "
                     "use --vcf-deployment-size small, or choose the ha model for medium or large.")

    if cli["storageLayout"] == "supplemental":
        # Optional: omitted means capacity beyond the vSAN pool spills to external storage;
        # a value moves that fixed share off vSAN (0 keeps everything on vSAN, like local).
        if cli["externalSharePct"] is not None and not 0 <= cli["externalSharePct"] <= 100:
            parser.error("--external-share must be between 0 and 100.")
    else:
        if cli["externalSharePct"] is not None:
            print("Warning: --external-share applies only to the supplemental layout; it is ignored.",
                  file=sys.stderr)
        cli["externalSharePct"] = None

    if str(cli["cpuOvercommit"]).strip().lower() != "measured":
        _check_ratio(cli["cpuOvercommit"], "--cpu-overcommit", parser)
    _check_ratio(cli["memoryOvercommit"], "--memory-overcommit", parser)
    _check_ratio(cli["diskOvercommit"], "--disk-overcommit", parser)


def _check_ratio(value, flag, parser):
    try:
        if parse_ratio(value) <= 0:
            raise ValueError
    except (ValueError, ZeroDivisionError):
        parser.error("{} must be a positive ratio such as 1.25:1.".format(flag))


def _default_output_path():
    """A timestamped output file in the current working directory, used when no
    -o is given, so the full JSON is always saved rather than dumped to the screen."""
    base = "evs-sizing-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = os.path.join(os.getcwd(), base + ".json")
    counter = 1
    while os.path.exists(candidate):
        candidate = os.path.join(os.getcwd(), "{}-{}.json".format(base, counter))
        counter += 1
    return candidate


def main(argv=None):
    config = Config.load()
    try:
        apply_user_defaults(config)
    except UserConfigError as error:
        print("The cli-defaults file did not pass validation:", file=sys.stderr)
        print("  - {}".format(error), file=sys.stderr)
        return 2
    parser = build_parser(config)
    args = parser.parse_args(argv)

    if not os.path.isfile(args.inventory):
        parser.error("inventory file not found: {}".format(args.inventory))

    # Never overwrite the inventory with the output (INP-10). Catch both a path that
    # resolves to the same location and, when the output already exists, the same file
    # reached by a different path or a symlink.
    if args.output and (
        os.path.realpath(args.output) == os.path.realpath(args.inventory)
        or (os.path.exists(args.output) and os.path.samefile(args.output, args.inventory))
    ):
        parser.error("--output must not be the inventory file; writing there would overwrite "
                     "the input. Choose a different output path.")

    environment_policy, policy_by_cluster = _parse_cluster_policies(args.vsan_storage_policy, parser)
    environment_tiering, tiering_clusters = _parse_tiering(args.memory_tiering)
    tiering_override = "on" if environment_tiering else ("off" if environment_tiering is False else None)

    job, cli = config.resolve(_overrides(args, environment_policy, tiering_override))
    if job["clusterLayout"] == "source":
        if args.max_cluster_size is not None:
            parser.error("--max-cluster-size applies only to --cluster-layout pooled. The source layout "
                         "keeps each source cluster whole and packs the clusters into EVS environments of at "
                         "most {} hosts; remove --max-cluster-size, or run with --cluster-layout pooled."
                         .format(config.constants["maxHostsPerEnvironment"]))
        # The source layout ignores a maxClusterSize from a user defaults file: its
        # pooled comparison uses the shipped default.
        cli["maxClusterSize"] = Config.load().default_for("maxClusterSize")
    _validate(config, job, cli, parser)

    pre_problems = validate_rvtools(args.inventory, cli["storageLayout"])
    if pre_problems:
        print("The RVTools export did not pass validation:", file=sys.stderr)
        for problem in pre_problems:
            print("  - {}".format(problem), file=sys.stderr)
        return 2

    try:
        inventory = read_rvtools(args.inventory, include_inactive=cli["includeInactive"],
                                 cpu_overcommit=cli["cpuOvercommit"],
                                 default_overcommit=config.constants["defaultCpuOvercommitWhenUnmeasured"])
    except InventoryError as error:
        print("Could not read the inventory: {}".format(error), file=sys.stderr)
        return 2

    if str(cli["cpuOvercommit"]).strip().lower() == "measured" and not inventory.measured_overcommit_available:
        # No host core data to measure from: fall back to the default planning ratio
        # so the run produces a sizing instead of failing, and flag it for the notes.
        cli["cpuOvercommit"] = config.constants["defaultCpuOvercommitWhenUnmeasured"]
        cli["_overcommitFallback"] = True

    if cli["storageLayout"] != "diskless" and inventory.rows_missing_storage:
        # In a local or supplemental run these machines size their vSAN capacity as
        # zero, which can recommend too few hosts, so surface them rather than
        # letting the run exit cleanly as if the storage were known.
        names = inventory.rows_missing_storage
        shown = ", ".join(names[:10])
        more = " (and {} more)".format(len(names) - 10) if len(names) > 10 else ""
        print("Warning: {} virtual machine(s) have no usable storage value (In Use and Provisioned "
              "both blank) and were sized with no storage: {}{}.".format(len(names), shown, more),
              file=sys.stderr)

    if inventory.rows_zero_compute:
        names = inventory.rows_zero_compute
        shown = ", ".join(names[:10])
        more = " (and {} more)".format(len(names) - 10) if len(names) > 10 else ""
        print("Warning: {} virtual machine(s) have no usable CPU or memory (blank or zero) and were "
              "excluded from sizing: {}{}.".format(len(names), shown, more), file=sys.stderr)

    if inventory.unrecognized_powerstates:
        values = ", ".join("'{}'".format(v) for v in inventory.unrecognized_powerstates)
        print("Warning: unrecognized Powerstate value(s) {}; those machines were treated as not "
              "powered on. The recognized values are poweredOn, poweredOff, and suspended."
              .format(values), file=sys.stderr)

    found = {c.name for c in inventory.clusters}
    if args.cluster:
        unknown = [name for name in args.cluster if name not in found]
        if unknown:
            parser.error("unknown cluster name(s): {}. Clusters found: {}."
                         .format(", ".join(unknown), ", ".join(sorted(found))))
    cli["_selectedClusters"] = list(args.cluster) if args.cluster else None

    if cli["managementCluster"] is not None:
        if job["clusterLayout"] == "pooled":
            parser.error("--management-cluster applies only to --cluster-layout source.")
        if cli["managementCluster"] not in found:
            parser.error("unknown --management-cluster '{}'. Clusters found: {}."
                         .format(cli["managementCluster"], ", ".join(sorted(found))))

    named = set(policy_by_cluster) | tiering_clusters
    if named and job["clusterLayout"] == "pooled":
        parser.error("per-cluster --vsan-storage-policy and --memory-tiering require --cluster-layout source.")
    unknown_named = sorted(n for n in named if n not in found)
    if unknown_named:
        parser.error("unknown cluster name(s) in --vsan-storage-policy/--memory-tiering: {}. "
                     "Clusters found: {}.".format(", ".join(unknown_named), ", ".join(sorted(found))))
    cli["_policyByCluster"] = policy_by_cluster
    cli["_tieringClusters"] = list(tiering_clusters)

    engine = Engine(config, job, cli)
    result = engine.build_result(inventory)

    if result["output"]["sizedVmCount"] == 0:
        # Nothing to size: no active virtual machines were counted (every machine
        # powered off or suspended, an unrecognized Powerstate, or an empty file).
        # Recommending the platform host floor for zero workload would mislead, so
        # stop like a bad input.
        print("No virtual machines to size: the inventory has no active virtual "
              "machines to count. If every machine is powered off or suspended, "
              "re-run with --include-inactive; otherwise check the Powerstate "
              "column values.", file=sys.stderr)
        return 2

    if not result["output"]["solutionOptions"]:
        # No host type can size the inventory: a virtual machine larger than one host,
        # or a cluster above its host maximum. Report and stop without writing a
        # sizing (like a bad input).
        print("No Amazon EVS host type can size this inventory:", file=sys.stderr)
        grouped = {}
        for unsizeable in result["output"].get("unsizeableOptions", []):
            grouped.setdefault(unsizeable["reason"], []).append(unsizeable["hostType"])
        for reason, types in grouped.items():
            print("  - {}: {}".format(", ".join(types), reason), file=sys.stderr)
        return 2

    post_problems = validate_sizing(result, engine.placement)
    if post_problems:
        print("The sizing output did not pass validation:", file=sys.stderr)
        for problem in post_problems:
            print("  - {}".format(problem), file=sys.stderr)
        return 1

    out_path = args.output or _default_output_path()
    write_result(result, out_path)

    sys.stdout.write("\n" + render_table(result))
    print("\nFull sizing (JSON) written to: {}\n".format(os.path.abspath(out_path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
