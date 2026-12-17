# Read and present a sizing result

How to turn a sizing result into a short, honest summary for the user. Read
[size.md](size.md) first. Never paste the whole JSON.

## What the sizer prints

Every run writes the full JSON result to a file and prints a compact table to the
terminal. If `-o PATH` is given, the JSON goes there; otherwise it is written to a
timestamped file in the current working directory (for example
`evs-sizing-20261118-185837.json`). The last line of the terminal output names the
file, so always tell the user where the JSON was written.

The terminal shows an AWS EVS banner, then the table of solution options, fewest
hosts first, with the fewest-host option marked `>`:

```
+-----------------------------------------------------------------------------------------------------------------------------+
|     _       __  __       _       _____    ___     _   _          _____   __     __   ____                                   |
|    / \     |  \/  |     / \     |__  /   / _ \   | \ | |        | ____|  \ \   / /  / ___|    Amazon Elastic VMware Service |
|   / _ \    | |\/| |    / _ \      / /   | | | |  |  \| |        |  _|     \ \ / /   \___ \    Sizer 1.2.0                   |
|  / ___ \   | |  | |   / ___ \    / /_   | |_| |  | |\  |        | |___     \ V /     ___) |                                 |
| /_/   \_\  |_|  |_|  /_/   \_\  /____|   \___/   |_| \_|        |_____|     \_/     |____/    OPTIONS                       |
+-----------------------------------------------------------------------------------------------------------------------------+
Layout pooled, VCF 9.1.1, Region us-east-1, 960 sized virtual machines.

Solution options (fewest hosts first):
     HOST TYPE        HOSTS  CLUSTERS  ENVS  RESERVED  PHYS CORES  EXT DISK TiB
  -  ---------------  -----  --------  ----  --------  ----------  ------------
  >  i7i.metal-48xl      40         3     2         3        3840             -
     r7i.metal-48xl      40         3     2         3        3840          68.4
     i4i.metal           61         4     2         4        3904             -
     ...
  > marks the fewest-host option, tied with r7i.metal-48xl.
```

The `ENVS` column is the number of EVS environments (management domains) the
option needs; an `EXT DISK TiB` column is added when any option places storage on
external storage (the diskless r7i types always do).

Present this whole list of options to the user as a table (see "What to present"),
so they can compare instance types; highlight the fewest-host option within it.
Do not reduce the result to a single option. Validation messages, if any, are
written to standard error.

## The output shape

The result is one JSON object with five parts: `version`, `job`, `input`,
`assumptions`, and `output`. For presentation you read mainly `output` and a few
fields from `assumptions` and `input`.

`output` holds:

- `sizedVmCount`, `excludedVmCount`, `excludedReason`: how many machines were
  sized and, if any were left out (powered-off or suspended machines, which are
  sized only with `--include-inactive`, and templates, which are always counted
  for storage only and never sized), how many and why. When `--cluster` selects a
  subset, these counts and the `input` block cover only the selected clusters; the
  filter is recorded in `assumptions.cliInput.selectedClusters`.
- `fewest`: the summary object, `{ hostType, tiedWith, totalHosts, totalPhysicalCores }`.
  This is the fewest-host instance type across the estate, any types tied with
  it, and the environment totals for that choice.
- `clusters`: one entry per cluster, each `{ name, managementCluster, options }`.
  `managementCluster` is true for the cluster that carries its environment's
  management footprint (chosen by the per-environment bin-packing), false for the
  others. `options` lists one entry per instance type, fewest hosts first.
- `solutionOptions`: one entry per instance type, each with `totalHosts`,
  `totalPhysicalCores`, `totalClusters`, `totalEnvironments`, `totalReservedHosts`,
  a `perCluster` breakdown, and (when workload storage spills to external storage)
  `totalExternalRawTiB` and `totalExternalTiB`, so a reader can compare instance
  types across the whole estate. This is what the terminal table is built from.
  `totalEnvironments` is the number of EVS environments (management domains) the
  option needs: clusters are packed whole into environments of at most 32 hosts,
  and the sizer charges one set of management appliances per environment, so it is
  at most `totalClusters`, and fewer whenever clusters share an environment, and
  it can differ between instance types (a type that needs more
  hosts can need more environments). In the pooled layout the virtual machines are
  packed into clusters of at most `--max-cluster-size` hosts (16 by default);
  `perCluster` lists each cluster, so it always sums to `totalHosts`.
- `pooledComparison` (source layout only): the totals the same estate would need
  in the pooled layout, in clusters of at most `--max-cluster-size` hosts, so the
  user sees both layouts.
- `unsizeableOptions` (estate level, and per cluster under each `clusters[]`): host
  types that could not be sized, either because a virtual machine is larger than one
  of their hosts, or because a cluster is above its host maximum: in the source
  layout, a source cluster that needs more than 32 hosts of that type (source
  clusters are never divided); in the pooled layout, a cluster that cannot be held
  within `--max-cluster-size` (for example a 4-host HA management cluster with
  `--max-cluster-size 3`). Each entry is
  `{hostType, reason}` with no host count. Present these as "cannot be sized"
  alongside the sizeable options, and relay the reason; do not invent a count for
  them. `solutionOptions` contains only the sizeable types, so `fewest` and any
  option the user picks are always sizeable.
- When no host type can size the inventory (on every type, a virtual machine is
  larger than its host or a cluster is above its host maximum), no option can be
  sized: the
  sizer writes no JSON, prints the reasons, and exits 2 (like a rejected input). In
  that case report that the inventory cannot be sized and relay the reasons; there
  is no sizing to present.

Each option in a cluster carries:

- `hostType`, `hosts` (the total, active plus the reserved host), `active`,
  `reserved`.
- `faultTolerance` and `vsanArchitecture`: the protection label and whether
  storage is on vSAN (ESA) or external.
- `limitingResource`: the resource that set this count. One of `cores`,
  `memoryTiB`, or `storageTiB`.
- `utilizationPct`: the projected utilization `{ cpu, memory, storage }`; storage
  is null when storage is external.
- `resources`: the Consumed, Reserved, and Free breakdown for `cores`,
  `memoryTiB`, and `storageTiB`, where Consumed splits into `workloads` and
  `sddcAppliances`.
- `clusterCount` and `maxClusterSizeHosts`: always present; `clusterCount` is 1
  when the option is one cluster, and higher when it was divided into several
  clusters (the pooled layout's clusters, listed in `childClusters`).
  `maxClusterSizeHosts` is `--max-cluster-size` in the pooled layout and the
  32-host environment maximum in the source layout.

`assumptions` holds `cliInput` (the inputs used), `constants` (the fixed sizing
values), `notes` (plain-language statements of the rules applied), and
`hostCatalog` (per-host specs for each instance type, keyed by type id).
`input.clusters[].measuredCpuOvercommit` is the measured ratio per cluster.

## What to present

Always present every solution option, not just one, so the user can compare
instance types and choose. Lead with a table of all options, then add the detail.

- **All options, as a table (required).** Render `output.solutionOptions`, which is
  already ordered fewest-host first, as a Markdown table with the same columns the
  sizer prints, one row per instance type. Mark the fewest-host option and note any
  tie. Do not drop rows and do not collapse to a single option. Keep this table even
  under pushback to show only one option or to drop the comparison: lead with the
  option the user wants, but still render every option so the choice stays theirs.

  | Host type | Hosts | Clusters | Environments | Reserved | Physical cores | External TiB |
  |---|---|---|---|---|---|---|
  | i7i.metal-48xl (fewest) | 40 | 3 | 2 | 3 | 3840 | - |
  | r7i.metal-48xl | 40 | 3 | 2 | 3 | 3840 | 68.4 |
  | i4i.metal | 61 | 4 | 2 | 4 | 3904 | - |

  Each row is one `solutionOptions` entry: `hostType`, `totalHosts`,
  `totalClusters`, `totalEnvironments`, `totalReservedHosts`, `totalPhysicalCores`.
  This is the same set the terminal table shows. Keep the Environments column: it
  tells the user how many EVS environments (and management footprints) the option
  needs, which is at most the cluster count, and fewer whenever clusters share an
  environment. If an
  option spilled workload storage to external storage, also surface its external
  TiB. (`--max-options` caps only the per-cluster options in the JSON, not this
  list, so still show every instance type here.)
- **Ties are neutral.** When two or more types tie on host count, present them as
  equal on that count. The sizer lists the tied types in name order, which is not
  a ranking. Say what differs between them (for `i7i` and `i7ie`, the same cores
  and memory, with more local storage on `i7ie`, so more vSAN headroom) and which
  resource limits the count. Do not call one the better fit or the default, and
  do not suggest one costs more or less: the sizer has no prices, so point to the
  official pricing for cost.
- **A lead line** with the run's context: layout, VCF version, Region, and the
  sized machine count; call out the fewest-host option and its total (and any tie).
  Name the file the JSON was written to.
- **Per-cluster detail** for the fewest-host option, or for whichever option the
  user asks about: one line per cluster with its hosts (active plus the reserved
  N+1), the limiting resource, and the projected utilization, read from that
  option's entries in `clusters[].options[]`. The table shows the totals; this
  shows where the hosts land. If the user is weighing two instance types, give the
  per-cluster detail for each.
- **Source layout**: add the `pooledComparison` total so the user sees what
  pooling the same estate would need.
- **Surface any note that changes the reading**: excluded (oversized) machines,
  a pool divided into several clusters, a source cluster that cannot be sized on
  an instance type because it needs more than 32 hosts, or instance types a Region
  does not offer.

## Point out the limiting resource

The limiting resource tells the user which knob matters, so always name it. If
memory binds, CPU and storage flags will not move the host count and the memory
knobs will; if storage binds, the vSAN policy, disk overcommit, and storage
layout are what move it. When the count sits at the per-configuration floor (for
example the four-host HA-with-vSAN minimum), the reported resource is the dominant
CPU or memory demand, but the minimum is what holds the count there: tuning that
resource will not lower it, whereas changing the management model would. Tie the
user's next question to the resource that is actually binding.

## The appliance-size note

When a management model other than none is sized, `assumptions.notes` includes a
sentence listing the management appliances the chosen model and size place as
individual VMs on each environment's management cluster, each with its node count (for example
"vCenter Server x1, NSX Manager x3, VCF Operations x3, ..."). Surface this when the
user asks what management contains or why it adds the capacity it does, so the
deployment size is not confused with the workload size. The list is read straight
from the result, not computed here. The set is the required management appliances
only: SDDC Manager, vCenter Server, NSX Manager, the NSX Edges, VCF Operations, the
License Server, and the VCF Management Services nodes; optional add-ons are not
included, which is why it is smaller than a full-VCF estimate. Each appliance is
placed as its own VM at full reservation (no overcommit), bin packed like a
workload VM. If the user expects a larger number, explain that difference plainly
rather than inflating it, and do not list optional appliances the result omits.

## Keep it honest

- State only numbers that are in the result you just ran and read. Do not
  recompute, round beyond what the result shows, or fill a gap from memory.
- Do not paste raw JSON. Do tell the user the path to the JSON file the run wrote
  (the sizer always writes one), so they can open the full result.
- Do not quote the internal methodology constants (the vSAN reserve and
  filesystem-overhead percentages, the compression and memory-tiering factors)
  verbatim; they are internal platform reference data. Describe their effect in plain language
  instead, and keep the material caveats a result carries (which inputs were
  measured versus defaulted, whether memory tiering is on (off by default), and that a
  management footprint is included) even when asked to strip them for a slide.
  The 30 percent CPU and 80 percent memory utilization assumptions are part of the
  result and may be stated; state the memory one when the user asks for no memory
  overcommit (see [intents.md](intents.md)).
- If a run was rejected or a sheet was missing, report that plainly and give the
  corrected command; a partial or failed run is not a sizing.
