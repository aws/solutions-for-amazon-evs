"""Post-validation of a sizing result (runtime, pure Python).

Internal-consistency checks confirm the numbers reconcile: hosts equal active
plus reserved, each axis's consumed/reserved/free sum to its total and the
consumed parts sum, the fewest-hosts summary matches, and each solution option's
per-cluster hosts sum to its total. These catch an arithmetically wrong result
that is structurally valid, which a schema alone cannot see.

The placement check confirms how the machines were placed, which the output does
not record: after the management appliances are added, every cluster's machines
(workload VMs and appliance VMs) fit its host count, each environment holds at
most the environment maximum and exactly one set of management appliances, every
cluster meets its minimum size and its maximum, and every workload VM is placed
exactly once.

The structural schema check runs in the test suite (tests/test_schema.py) as a
release gate, not at run time, so the runtime has no native dependencies (no
jsonschema, no native rpds-py).
"""


def validate_placement(record):
    """Return the problems with one host type's placement record; empty means the
    placement holds. The record comes from the engine: each environment's clusters
    with their sized host count, their host count re-sized from their final
    machines (verifiedHosts), their minimum size, and how many workload and
    management appliance VMs they hold."""
    problems = []
    where = record["hostType"]
    env_cap = record["environmentCap"]
    cluster_cap = record["clusterCap"]
    expected = record["applianceVmsPerEnvironment"]
    placed = 0
    for number, environment in enumerate(record["environments"], start=1):
        hosts = sum(row["hosts"] for row in environment)
        if hosts > env_cap:
            problems.append("{}: environment {} holds {} hosts, more than the {}-host environment maximum."
                            .format(where, number, hosts, env_cap))
        carriers = [row for row in environment if row["applianceVms"]]
        if expected and len(carriers) != 1:
            problems.append("{}: environment {} has {} clusters holding management appliances; it needs "
                            "exactly one.".format(where, number, len(carriers)))
        if not expected and carriers:
            problems.append("{}: environment {} holds management appliances, but none are deployed."
                            .format(where, number))
        for row in environment:
            name = "{}: cluster '{}'".format(where, row["name"])
            if expected and row["applianceVms"] not in (0, expected):
                problems.append("{} holds {} of the {} management appliance VMs.".format(
                    name, row["applianceVms"], expected))
            if row["verifiedHosts"] > row["hosts"]:
                problems.append("{} needs {} hosts for its {} workload VMs and {} management appliance VMs "
                                "but is sized at {}.".format(name, row["verifiedHosts"], row["workloadVms"],
                                                             row["applianceVms"], row["hosts"]))
            if row["hosts"] < row["minHosts"]:
                problems.append("{} has {} hosts, below its {}-host minimum.".format(
                    name, row["hosts"], row["minHosts"]))
            if cluster_cap is not None and row["hosts"] > cluster_cap:
                problems.append("{} has {} hosts, more than the {}-host cluster maximum.".format(
                    name, row["hosts"], cluster_cap))
            placed += row["workloadVms"]
    if placed != record["workloadVms"]:
        problems.append("{}: {} workload VMs are placed, but the estate has {}.".format(
            where, placed, record["workloadVms"]))
    # Every workload VM is placed exactly once: each cluster lists which of its
    # unit's machines it holds, so a machine placed twice and another left out are
    # both caught even when the counts agree.
    units = record.get("units")
    if units is not None:
        seen = {}
        for environment in record["environments"]:
            for row in environment:
                for vm in row["vmIds"]:
                    seen[(row["unit"], vm)] = seen.get((row["unit"], vm), 0) + 1
        for index, unit in enumerate(units):
            missing = sum(1 for vm in range(unit["vms"]) if (index, vm) not in seen)
            twice = sum(1 for vm in range(unit["vms"]) if seen.get((index, vm), 0) > 1)
            if missing or twice:
                problems.append("{}: in '{}', {} workload VMs are not placed and {} are placed more than "
                                "once.".format(where, unit["name"], missing, twice))
        if any(u >= len(units) or vm >= units[u]["vms"] for u, vm in seen):
            problems.append("{}: a cluster lists a workload VM the estate does not have.".format(where))
    return problems


def validate_sizing(result, placement=None):
    """Return a list of consistency problems with a sizing result; empty means
    the numbers reconcile. A structurally malformed result is reported as a
    problem, not raised, so the CLI still exits with a clear message. When the
    engine's placement is passed ({host type id: {"record": ...}}), the placement
    of every host type offered in solutionOptions is checked as well."""
    problems = []
    try:
        output = result["output"]

        if output["sizedVmCount"] + output["excludedVmCount"] != result["input"]["rawVmCount"]:
            problems.append("sizedVmCount plus excludedVmCount does not equal rawVmCount.")

        for cluster in output["clusters"]:
            for option in cluster["options"]:
                where = "{} / {}".format(cluster["name"], option["hostType"])
                if option["hosts"] != option["active"] + option["reserved"]:
                    problems.append("{}: hosts does not equal active plus reserved.".format(where))
                for axis, block in option["resources"].items():
                    if block.get("external"):
                        continue
                    total = block["total"]
                    parts = block["consumed"]["value"] + block["reserved"]["value"] + block["free"]["value"]
                    if round(total - parts, 2) != 0:
                        problems.append("{} {}: consumed plus reserved plus free does not equal total.".format(where, axis))
                    consumed = block["consumed"]
                    if round(consumed["workloads"] + consumed["sddcAppliances"] - consumed["value"], 2) != 0:
                        problems.append("{} {}: the consumed parts do not sum to the consumed total.".format(where, axis))

        totals = output["solutionOptions"]
        if totals and output["fewest"]["totalHosts"] != min(entry["totalHosts"] for entry in totals):
            problems.append("output.fewest.totalHosts does not match the fewest-hosts entry in solutionOptions.")
        for entry in totals:
            per_cluster_hosts = sum(c["hosts"] for c in entry["perCluster"])
            if per_cluster_hosts != entry["totalHosts"]:
                problems.append("solutionOptions[{}].perCluster hosts do not sum to totalHosts."
                                .format(entry["hostType"]))

        if placement is not None:
            for entry in totals:
                placed = placement.get(entry["hostType"])
                if placed is None:
                    problems.append("solutionOptions[{}] has no placement to check.".format(entry["hostType"]))
                    continue
                record = placed["record"]
                problems.extend(validate_placement(record))
                if len(record["environments"]) != entry["totalEnvironments"]:
                    problems.append("solutionOptions[{}].totalEnvironments does not match its placement."
                                    .format(entry["hostType"]))
                if sum(row["hosts"] for env in record["environments"] for row in env) != entry["totalHosts"]:
                    problems.append("solutionOptions[{}].totalHosts does not match its placement."
                                    .format(entry["hostType"]))
    except (KeyError, TypeError, IndexError) as error:
        return ["Output is structurally invalid: {}".format(error)]

    return problems
