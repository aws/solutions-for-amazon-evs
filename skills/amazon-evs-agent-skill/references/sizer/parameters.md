# Sizer parameters

Every command-line input the sizer accepts, its default, its accepted values,
and how it changes the result. Pass a flag only when the user asked for the
behavior; otherwise rely on the default. Read [size.md](size.md) first.

Only the inputs a sizing is allowed to vary are flags. Everything else (the
overheads, slack, compression, utilization factors, per-host specs, and
management footprints) lives in the config files and is changed as described in
[config-changes.md](config-changes.md). Every value is documented inline in the
config files under `Plan/EVS-Sizer/sizer/config/`.

## The positional input

The RVTools export path is the one required argument and has no default:

```
evs-sizer <path-to-rvtools.xlsx> [flags]
```

The sizer reads the vInfo sheet (one row per virtual machine) and, when present,
the vHost sheet (one row per host, which gives each cluster its measured
vCPU-to-core ratio). A structurally unreadable export is reported and the run
stops. A missing vHost sheet is tolerated: the sizer falls back to the default
planning CPU ratio and records that assumption in the result, so the run still
produces a sizing rather than stopping.

## The flags

| Flag | Default | Accepted values | Effect |
|---|---|---|---|
| `-o`, `--output` | timestamped file in the working directory | a file path | Where the full JSON result is written. Every run writes the JSON to a file and prints a table to the terminal; with no `-o`, the file is named `evs-sizing-<timestamp>.json` in the current directory. Presentation only; does not change any number. |
| `--region` | us-east-1 | a cataloged Region id | Records the Region and drops any instance type that Region does not offer from the options, host catalog, and totals. An unknown Region is rejected. |
| `--vcf-version` | 9.1.1 | 9.0.2, 9.1.0, 9.1.1 | Selects the per-version management appliance footprint. Any other value is rejected. |
| `--cluster-layout` | pooled | pooled, source | pooled packs every machine into clusters of at most `--max-cluster-size` hosts (16 by default); source sizes one cluster per source cluster, kept whole (clusters too small to meet the minimum size are combined into one, named in the notes), and adds a pooled comparison. Both pack whole clusters into 32-host environments. |
| `--cluster` | all | a source cluster name (repeatable) | Size only the named cluster or clusters. An unknown name is rejected. |
| `--management-deployment-model` | ha | none, simple, ha | The management appliance availability model. none adds no management footprint because it assumes the customer brings their own existing VCF management; it is not a greenfield choice, since EVS still stands up management on a new build. |
| `--vcf-deployment-size` | medium | small, medium, large | The management appliance size. A larger size adds a larger footprint to the carrying cluster. |
| `--management-cluster` | auto (bin-packed) | a source cluster name | Recorded for reference only. The source layout bin-packs clusters into 32-host EVS environments and puts management on each environment's management cluster (reported as `managementCluster` in the output); this flag does NOT move the footprint. An unknown name is rejected, and it may not be combined with the pooled layout. |
| `--include-inactive` | off | a flag | Also size powered-off and suspended machines. Raises demand when set. |
| `--cpu-overcommit` | measured | measured, or a ratio such as 4:1 | measured reads each cluster's ratio from the inventory; a planning ratio sets the vCPU-to-core density instead. A higher ratio lowers hosts when CPU is the limit. |
| `--memory-overcommit` | 1:1 | a ratio such as 1.25:1 | The virtual-to-physical memory ratio. 1:1 plans for no memory overcommit; the fixed 80 percent memory utilization assumption still applies, so at 1:1 physical memory is planned for 80 percent of the configured workload memory. A higher ratio divides memory demand further and lowers hosts when memory is the limit. |
| `--disk-overcommit` | 1:1 | a ratio such as 2:1 | The consumed-disk-to-physical storage ratio, applied to the In Use capacity. A higher ratio lowers vSAN demand and lowers hosts when storage is the limit. |
| `--storage-layout` | supplemental | local, supplemental, diskless | supplemental (default) keeps vSAN as the primary datastore and places capacity beyond the vSAN pool on external storage; local keeps all workload storage on vSAN and grows hosts to fit; diskless places all storage on external storage. |
| `--external-share` | none | a percent 0 to 100 | The percent of storage moved to external storage in the supplemental layout. Optional: omit to spill capacity beyond the vSAN pool; `0` keeps everything on vSAN (same as local). Ignored for other layouts. |
| `--vsan-storage-policy` | auto | auto, ftt1-raid1, ftt1-raid5, ftt2-raid1, ftt2-raid6 | The storage protection scheme, which sets the capacity multiplier. More protection raises hosts when storage is the limit. Per-cluster form `NAME=policy` in the source layout. |
| `--memory-tiering` | off | off, all, or a cluster name | Memory tiering is off by default. Pass `all` (or `on`) to turn it on everywhere; a cluster name tiers only that cluster. On raises usable memory per host and lowers hosts when memory is the limit; the default off gives the higher count. |
| `--max-cluster-size` | 16 | 1 to 32 | Pooled layout only. The most hosts per cluster: the virtual machines are packed into clusters of at most this many hosts, each with its own reserved host, and the clusters are packed whole into EVS environments of at most 32 hosts, with one set of management appliances per environment. A value above 32 is REJECTED (not clamped), because an EVS environment holds at most 32 hosts. The source layout keeps each source cluster whole and REJECTS this flag (a value in a user defaults file is ignored); its pooled comparison uses the default of 16. When either rejection happens, surface the sizer's error and its corrective command and do not present a sizing. |
| `--max-options` | all | a positive integer | Cap on the per-cluster options listed in the JSON. Presentation only; does not change any host count or the terminal table of solution options. |

## Output

Every run writes the full JSON result to a file and prints a compact table of the
solution options (fewest hosts first) to the terminal; the last line names the
file. With `-o PATH` the JSON goes to PATH; without it, to a timestamped file in
the current working directory. See [output.md](output.md).

## How overcommit is read

`--cpu-overcommit measured` (the default) reads the measured vCPU-to-core ratio
from each cluster's vHost rows, so each cluster keeps its own observed density.
A planning ratio such as `--cpu-overcommit 4:1` overrides that with a single
density for every cluster; use it when the user wants to plan for a target
rather than reproduce what the inventory measured. In both modes the CPU
utilization factor is applied before vCPU is converted to cores, so a planning
ratio is a density assumption, not a utilization assumption.

The measured ratio is reported per cluster under `input.clusters[].measuredCpuOvercommit`
for transparency; it is an observation, not the value used, unless the model is
measured.

## Per-cluster overrides (source layout only)

Two flags take a per-cluster form, and only in the source layout, where clusters
keep their source identity:

- `--vsan-storage-policy NAME=ftt2-raid6` sets the policy for the cluster named
  NAME and leaves the rest on the estate-wide value. Repeat for several.
- `--memory-tiering NAME` tiers just that cluster. Because tiering is off by
  default, naming one cluster turns it on for only that cluster; `all` (or `on`)
  turns it on everywhere.

In the pooled layout the clusters are formed by the sizer, not read from the
inventory, so there is no source cluster to target; pass the plain estate-wide
form.

## Storage layout detail

- `local`: all workload storage stays on vSAN.
- `diskless`: all workload storage goes to external storage, and the sizer
  reports the external capacity it needs but does not size it into hosts.
- `supplemental` (default): vSAN is the primary datastore. Without
  `--external-share`, the capacity beyond the vSAN pool spills to external
  storage; with it, that fixed share moves to external storage.

The diskless instance types (the `r7i` hosts) always place storage externally,
whichever layout is chosen; that is why their options report external storage
and no storage utilization.

## Validation and rejects

Every listed flag rejects a value outside its accepted set, so a typo or an
unsupported value stops the run with a clear message rather than sizing against a
wrong assumption. Specifically: an unknown Region, a `--vcf-version` that is not
one of the three cataloged versions, an unknown `--cluster` or
`--management-cluster` name, a `--management-cluster` with the pooled layout, a
`--max-cluster-size` above 32 (the EVS per-environment cap), a
`--max-cluster-size` with the source layout, and an out-of-range ratio or percent
are all rejected. When a run is rejected, report the message and the corrected command
verbatim and stop; do not guess a substitute value or present a sizing.
