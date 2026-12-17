# From plain language to the right flags

Map what the user actually said to the smallest set of flags that expresses it,
and leave everything else on the default. Read [size.md](size.md) first, and
[parameters.md](parameters.md) for each flag's values and effect.

The guiding rule: set only the flags the user implied. Do not ask about an input
the user did not raise, and do not add a flag to be thorough. A sizing with no
flags but the file path is a valid and common request.

## The intent map

| The user says (or means) | Intent | Flag |
|---|---|---|
| "in eu-west-1", "Frankfurt", "the London Region" | pick a Region | `--region <id>` |
| "keep my clusters separate", "per cluster", "cluster by cluster" | size each source cluster | `--cluster-layout source` |
| "combine everything", "one big cluster", "pool it all" | pool every machine into clusters of at most 16 hosts (no source boundaries) | `--cluster-layout pooled` (default) |
| "only the Production cluster", "just Analytics and Web" | restrict to named clusters | `--cluster <name>` (repeat) |
| "no management domain", "I already run VCF management", "skip the appliances" | no management footprint | `--management-deployment-model none` |
| "simple management", "non-HA management" | simple management (small size only) | `--management-deployment-model simple --vcf-deployment-size small` |
| "highly available management", "HA management" | HA management (default) | `--management-deployment-model ha` |
| "small / medium / large appliances", "size the management for a big estate" | management appliance size | `--vcf-deployment-size <size>` |
| "put management on the X cluster" | note a preferred management cluster (source only; recorded for reference) | `--management-cluster <name>` |
| "include powered-off VMs", "count everything, even suspended" | size inactive machines too | `--include-inactive` |
| "plan for 4:1 CPU", "4 vCPU per core", "assume 4:1 consolidation" | planning CPU density | `--cpu-overcommit 4:1` |
| "use what the inventory shows", "measured CPU" | measured CPU density (default) | `--cpu-overcommit measured` |
| "no memory overcommit", "1:1 memory", "do not overcommit RAM" | memory ratio (1:1 is the default; the 80 percent memory utilization assumption still applies) | `--memory-overcommit 1:1` |
| "over-subscribe disk 2:1", "assume 2:1 on disk" | storage ratio | `--disk-overcommit 2:1` |
| "move storage to FSx / external", "offload some storage" | external storage | `--storage-layout supplemental --external-share <pct>` |
| "all storage external", "diskless hosts", "no vSAN" | all external storage | `--storage-layout diskless` |
| "use FTT:2", "RAID-6", "more protection", "two failures to tolerate" | explicit vSAN policy | `--vsan-storage-policy ftt2-raid6` |
| "FTT:2 on the Production cluster only" | per-cluster policy (source only) | `--vsan-storage-policy Production=ftt2-raid6` |
| "turn on memory tiering", "use memory tiering", "tier memory everywhere" | memory tiering on (it is off by default) | `--memory-tiering all` |
| "no memory tiering", "size without tiering" (already the default) | tiering off everywhere | (default; `--memory-tiering off` is the explicit form) |
| "tier only the Analytics cluster" | per-cluster tiering (source only) | `--memory-tiering Analytics` |
| "clusters of at most 8 hosts", "allow clusters up to 32 hosts" | maximum hosts per cluster (pooled layout only, 1-32, default 16) | `--cluster-layout pooled --max-cluster-size <n>` |
| "just the top 2 options", "only show the best option" | cap options shown | `--max-options <n>` |
| "write it to a file", "save the result", "give me the JSON" | write a file | `-o <path>` |

If a request names a value that is not in this map (an overhead, slack,
compression, a utilization factor, a per-host spec, or a footprint number), it
is a config-value change, not a flag. Go to [config-changes.md](config-changes.md).

## Reading the intent behind the words

- **Cluster size applies to the pooled layout only.** `--max-cluster-size`
  accepts 1-32 and defaults to 16 hosts: the pooled layout packs the virtual
  machines into clusters of at most that many hosts and packs the clusters whole
  into 32-host environments. The source layout keeps each source cluster whole and
  rejects the flag, so never pass it with `--cluster-layout source`. If the user
  asks for clusters *above* 32 (for example "clusters of 48"), do not pass it: an
  EVS environment holds at most 32 hosts and the sizer rejects a larger value. In
  the source layout, a source cluster that needs more than 32 hosts of an instance
  type cannot be sized on that type; relay the sizer's reason and suggest the
  pooled layout. If a run is rejected, relay the sizer's message and corrected
  command and stop.
- **1:1 memory still sizes 80 percent of configured memory.** "No memory
  overcommit" is the default `--memory-overcommit 1:1`. The sizer still applies
  its fixed 80 percent memory utilization assumption, so at 1:1 it plans physical
  memory for 80 percent of the configured workload memory. Say so when the user
  asks for no overcommit; it is a fixed methodology value, not a flag.
- **Scope first.** Decide whether the user wants the estate pooled or kept per
  source cluster, and whether they want only some clusters. Pooled is the default:
  it ignores the source cluster boundaries and packs the machines into clusters of
  at most 16 hosts, each with its own reserved host, so it can need more or fewer
  hosts than source. Source mirrors their current cluster boundaries and adds a
  pooled comparison so they see both. If a user asks for "one cluster" on an
  estate that needs more than 16 hosts, explain the 16-host default and offer
  `--max-cluster-size` up to 32. "How many hosts total" with no cluster language
  means pooled; "how does each cluster size" means source.
- **The limiting resource drives the follow-up.** After the first run, the
  limiting resource (see [output.md](output.md)) tells you which knob matters. If
  memory binds, CPU and storage flags will not move the count, and only the
  memory knobs will (memory overcommit, memory tiering). If the user asks "how do
  I need fewer hosts", point them at the knob for the resource that is actually
  binding, not a generic one.
- **Measured versus planning density.** "Size it as it runs today" is the
  measured default. "Plan for 4:1" or any target ratio is a planning override.
  Do not switch to a planning ratio unless the user gave one.
- **Management model and size.** HA medium is the default. Only change the model
  or size when the user says so (for example "we already have management" means
  none; "this is a large estate" is not by itself a reason to change the
  appliance size, which is about the management footprint, not the workload).
- **Which cluster carries management is not something the flag sets.** The sizer
  charges one management footprint per EVS environment, and in the source layout
  it bin-packs clusters into 32-host environments and puts management on each
  environment's management cluster (the first, largest cluster placed there),
  reported as `managementCluster: true` in the output. `--management-cluster`
  only records a preference for reference; it does not move the footprint. If the
  user says "put management on Analytics", you may record the flag, but read the
  output's `managementCluster` flags and tell them where management actually
  landed rather than claiming the flag placed it.

## Multiple intents in one request

Combine the flags; do not run several times unless the user wants a comparison.
"Size Production and Analytics per cluster with FTT:2 on Production and memory
tiering on Analytics" is one run:

```
evs-sizer "<file>" --cluster-layout source --cluster Production --cluster Analytics \
  --vsan-storage-policy Production=ftt2-raid6 --memory-tiering Analytics
```

When the user asks "what if" against a prior run (for example "now pool it"),
keep every flag from the prior command and change only what the new
phrasing implies, so the two results are comparable.

## When there is no file path

The RVTools path is the only input with no default. Two cases:

- **The user wants a sizing but gave no file.** Ask for the `.xlsx` path and
  nothing else. Do not ask about Region, layout, or any other input; those have
  defaults and the user has not raised them.
- **The user keeps the sizing conceptual.** If the user is asking about sizing in
  the abstract (for example totals in their head, no inventory, no intent to run
  the tool), do not invent a host count. Frame the dimensions the sizing depends
  on (cores and the CPU density, memory and its overcommit, storage and the vSAN
  policy, plus the management footprint and the reserved host), and offer to run
  the sizer the moment they have an RVTools export. This is the conceptual path;
  the tool-driven path above produces the number only from a real run. Either
  way, never state a host count you did not compute from a run.
