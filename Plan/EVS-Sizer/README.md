# Amazon EVS Sizer

Work out how many Amazon EVS hosts a VMware estate needs. The sizer reads an
RVTools export of an existing vSphere environment and writes a JSON file that,
for each cluster, lists how many hosts of each EVS instance type would carry the
workload, which resource sets that count, and how full each host would run.

It runs entirely offline: no AWS calls and no network dependency. The same input
always produces the same output, so a result is repeatable and easy to compare
across instance types and layouts.

The sizer also works with the Amazon EVS agent skill, which runs it for you
from a plain-language request; see "Using the sizer with the Amazon EVS agent
skill" below.

## How it works

You give it one RVTools workbook. The sizer reads two sheets: vInfo, one row per
virtual machine, and vHost, one row per host. From vInfo it takes each machine's
vCPU, memory, storage, power state, template flag, and cluster. From vHost it
takes each host's physical core count, which gives the measured vCPU-to-core
ratio for every cluster.

It then sizes each cluster against every EVS instance type and reports the
options fewest hosts first. The active host count comes from bin packing the
virtual machines onto hosts by cores and memory, so the result reflects how the
machines actually fit, not only how aggregate demand divides into host capacity.
The reserved host for vSphere
HA is added on top, and storage is sized against the cluster total because vSAN
is a shared pool rather than a per-host resource.

- **Cores.** A host offers its physical cores plus an allowance for
  multithreading, less any CPU headroom. A machine's core demand is vCPU times
  the 30 percent CPU utilization assumption, divided by the overcommit ratio,
  which is measured from the inventory unless you supply a planning ratio.
- **Memory.** A host offers its memory, less the hypervisor overhead, times the
  memory tiering factor. A machine's memory demand is configured memory times the
  80 percent memory utilization assumption, divided by the memory overcommit ratio.
  At the default 1:1 ratio (no memory overcommit) the sizer therefore plans
  physical memory for 80 percent of the configured workload memory.
- **Storage.** The cluster offers its raw vSAN capacity, less the vSAN ESA
  overheads that scale with cluster size (global metadata, the operations reserve,
  and a host rebuild reserve), times compression and divided by the protection
  multiplier and the log-structured filesystem overhead. Every host contributes
  disk to the shared vSAN pool, including the vSphere HA reserved host. Diskless
  host types place all storage on external storage, which the sizer reports but
  does not size into EVS hosts.

The VCF management appliances (the required management-domain appliances) are
charged once per EVS environment, placed as individual VMs bin-packed like workload
VMs, with no overcommit. An
environment holds at most 32 hosts and one of its clusters, its management
cluster, hosts the appliances, so both layouts pack whole clusters into 32-host
environments and add the appliances once per environment. Every value the sizer applies is written into the
output, so a result explains itself without any outside reference.

## Requirements

- Python 3.10 or newer.
- One runtime dependency, [openpyxl](https://openpyxl.readthedocs.io/), to read
  the RVTools workbook. The install step below pulls it in for you.

## Install

Install from this directory into a virtual environment:

```
python3 -m venv .venv
source .venv/bin/activate
pip install .
```

This installs the sizer and `openpyxl` and puts the `evs-sizer` command on your
PATH while the environment is active.

## Quick start

```
# Size your own export; the full JSON is saved to a timestamped file and a
# table of the options is printed to the screen.
evs-sizer path/to/your-rvtools.xlsx --region us-east-1

# Choose where the JSON is written.
evs-sizer path/to/your-rvtools.xlsx --region us-east-1 -o sizing.json
```

Every run writes the full JSON result to a file and prints a compact table of the
solution options, fewest hosts first, to the terminal. With `-o` the JSON goes to
that path; without it, to a timestamped file in the current working directory
(`evs-sizing-<timestamp>.json`), whose path is printed on the last line. Any
validation messages go to standard error. For the bundled
`samples/sample-rvtools.xlsx` with the default inputs (pooled layout, HA medium
management, clusters of at most 16 hosts), the table reads:

```
+-----------------------------------------------------------------------------------------------------------------------------+
|     _       __  __       _       _____    ___     _   _          _____   __     __   ____                                   |
|    / \     |  \/  |     / \     |__  /   / _ \   | \ | |        | ____|  \ \   / /  / ___|    Amazon Elastic VMware Service |
|   / _ \    | |\/| |    / _ \      / /   | | | |  |  \| |        |  _|     \ \ / /   \___ \    Sizer 1.2.0                   |
|  / ___ \   | |  | |   / ___ \    / /_   | |_| |  | |\  |        | |___     \ V /     ___) |                                 |
| /_/   \_\  |_|  |_|  /_/   \_\  /____|   \___/   |_| \_|        |_____|     \_/     |____/    OPTIONS                       |
+-----------------------------------------------------------------------------------------------------------------------------+
Layout pooled, VCF 9.1.1, Region us-east-1, 960 sized virtual machines.
60 virtual machine(s) excluded: powered-off or suspended virtual machines, and templates; templates are counted for storage only

Solution options (fewest hosts first):
     HOST TYPE        HOSTS  CLUSTERS  ENVS  RESERVED  PHYS CORES  EXT DISK TiB
  -  ---------------  -----  --------  ----  --------  ----------  ------------
  >  i7i.metal-48xl      40         3     2         3        3840             -
     r7i.metal-48xl      40         3     2         3        3840          68.4
     i4i.metal           61         4     2         4        3904             -
     i7i.metal-24xl      80         5     3         5        3840             -
     i7ie.metal-24xl     80         5     3         5        3840             -
     r7i.metal-24xl      80         5     3         5        3840          72.8
  > marks the fewest-host option, tied with r7i.metal-48xl.
```

## Preparing the RVTools export

Export the environment with RVTools and keep the default sheet names. The sizer
reads:

| Sheet | Columns used |
|---|---|
| vInfo | VM, Powerstate, Template, CPUs, Memory, In Use MiB (or Provisioned MiB), Cluster |
| vHost | Host, Cluster, # CPU, Cores per CPU, # Cores |

A few rules apply while reading:

- Powered-off and suspended machines are left out unless you pass
  `--include-inactive`.
- Templates are counted toward storage only, never toward cores or memory.
- Machines whose name begins with `vCLS` are vSphere cluster services and are
  skipped.
- Memory is read in MiB, as RVTools writes it.
- Storage is the consumed In Use capacity in MiB, falling back to provisioned
  when the In Use column is absent.

## Command-line inputs

Only the inputs a sizing is allowed to vary are exposed as flags. Everything
else comes from the config files. A flag given here takes precedence over its
default; when a flag is omitted, the default from
[sizer/config/cli-defaults.json](sizer/config/cli-defaults.json) is
used.

| Flag | Default | Meaning |
|---|---|---|
| `-o`, `--output` | timestamped file in the working directory | Where the full JSON is written. With no `-o`, it goes to `evs-sizing-<timestamp>.json` in the current directory; a table is always printed to the terminal. |
| `--region` | us-east-1 | AWS Region. Must be a cataloged Region; instance types a Region does not offer are left out of its options. |
| `--vcf-version` | 9.1.1 | VCF version to size for: one of 9.0.2, 9.1.0, or 9.1.1. Any other value is rejected. |
| `--cluster-layout` | pooled | `pooled` packs every machine into clusters of at most `--max-cluster-size` hosts; `source` sizes one cluster per source cluster, kept whole (clusters too small to meet the minimum size on any host type are combined into one, named in the notes), and adds a pooled comparison. Both pack whole clusters into 32-host environments. |
| `--cluster` | all | Size only the named cluster; repeat for several. |
| `--management-deployment-model` | ha | Management appliance node count: `none`, `simple`, or `ha`. |
| `--vcf-deployment-size` | medium | Management appliance size: `small`, `medium`, or `large`. |
| `--management-cluster` | auto | Recorded for reference. The source layout chooses each environment's management cluster by bin-packing clusters into 32-host environments. |
| `--include-inactive` | off | Also size powered-off and suspended machines. |
| `--cpu-overcommit` | measured | `measured`, or a planning ratio such as `4:1`. |
| `--memory-overcommit` | 1:1 | Virtual-to-physical memory ratio. 1:1 plans for no memory overcommit; the 80 percent memory utilization assumption still applies, so physical memory is planned for 80 percent of configured memory. |
| `--disk-overcommit` | 1:1 | Consumed-disk-to-physical storage ratio. |
| `--storage-layout` | supplemental | `supplemental` (default), `local`, or `diskless`. |
| `--external-share` | none | Percent of storage moved to external storage in the supplemental layout. Optional: omit to spill the overflow; `0` keeps all on vSAN. |
| `--vsan-storage-policy` | auto | `auto`, or an explicit `ftt1-raid1`, `ftt1-raid5`, `ftt2-raid1`, `ftt2-raid6`. Prefix `NAME=` to set one cluster in the source layout. |
| `--memory-tiering` | off | Off by default. `all` (or `on`) turns it on everywhere; a cluster name tiers only that cluster. |
| `--max-cluster-size` | 16 | Pooled layout only: the most hosts per cluster. The machines are packed into clusters of at most this many hosts, each with its own reserved host, and the clusters are packed whole into 32-host environments. A value above 32 is rejected (an EVS environment holds at most 32 hosts). The source layout keeps each source cluster whole, rejects this flag, and ignores a value from a user defaults file; its pooled comparison uses the default of 16. |
| `--max-options` | all | Cap on the number of instance-type options returned per cluster. |

### Cluster layout

An Amazon EVS environment holds at most 32 hosts and one set of management
appliances. Several clusters can share an environment, and a cluster never spans
two. Both layouts pack whole clusters into environments, so management is charged
once per environment, on its management cluster, where the appliances are packed
in as individual VMs.

`pooled` ignores the source cluster boundaries and packs every machine into
clusters of at most `--max-cluster-size` hosts (16 by default). Each cluster is
filled before the next is opened and carries its own reserved host, and the
management cluster holds the appliances within the same limit. The option reports
the clusters, their count, and the maximum.

`source` keeps each cluster read from the inventory whole and packs the clusters
into environments, largest first; a cluster that does not fit an open environment
opens a new one. A source cluster that needs more than 32 hosts of an instance
type cannot be sized on that type, and the reason names the host count it needs.
Source clusters too small to meet the minimum cluster size on any instance type
are combined into one cluster; when that combined cluster needs more than 32
hosts of a type, it is divided into clusters of at most 32 hosts on that type.
Source clusters themselves are never divided. The source layout also adds a
pooled comparison,
so you can see both the per-cluster result and what the same machines would need
pooled.

### Storage layout

`supplemental` (the default) keeps vSAN as the primary datastore: hosts are sized
on CPU and memory, and capacity beyond the vSAN pool is placed on external storage,
which it reports. Add `--external-share` to move a fixed share off vSAN instead (and
grow hosts to fit the vSAN share); `0` keeps everything on vSAN. `local` keeps all
workload storage on vSAN and grows hosts until it fits, with no external storage.
`diskless` places all storage on external storage and reports the capacity it needs.
The diskless instance types (the `r7i` hosts) always place storage externally,
whichever layout you pick.

## The output file

The result is one self-contained JSON object with five parts:

```
{
  "version":     "1.2.0",
  "job":         { region, vcfVersion, clusterLayout, status },
  "input":       { the inventory read from the export },
  "assumptions": { cliInput, constants, notes, hostCatalog },
  "output":      { fewest summary, per-cluster options, solutionOptions }
}
```

`input` records what was read: the raw machine count and, per cluster, the
machine counts, totals, and measured CPU overcommit. `assumptions` records every
value applied, split into the command-line inputs, the fixed constants, and
plain-language notes on the rules, and the host catalog of per-host instance-type
specs. `output` holds the sizing: a `fewest` summary (the fewest-host instance
type, any ties, and the estate totals across all EVS environments), then each cluster
carries one option per instance type, fewest hosts first, and each option
reports its host count, the limiting resource, projected utilization, and the
Consumed, Reserved, and Free breakdown for cores, memory, and storage. An option
divided into several clusters lists them and their count; `solutionOptions` lists
each instance type with its total hosts, clusters, environments, reserved hosts,
and a per-cluster breakdown; and the
source layout adds a `pooledComparison` alongside the per-cluster clusters.

Within every axis, `consumed + reserved + free` equals `total`, and each
part sums to its total, so the numbers reconcile exactly. The output validates
against [sizer/schema/evs-sizing.schema.json](sizer/schema/evs-sizing.schema.json).
Worked results are in [samples/](samples/).

`samples/sample-rvtools-storage-heavy.xlsx` is a storage-bound estate: one
cluster of file servers with large disks and little memory. At the defaults,
capacity beyond the vSAN pool goes to external storage, so memory still limits
every type. Keep the storage on vSAN to see the local-storage difference
between the 24xl types:

```bash
evs-sizer samples/sample-rvtools-storage-heavy.xlsx --region us-east-1 --storage-layout local
```

| Instance type | Hosts, defaults | Hosts, `--storage-layout local` | Limit with `local` |
|---|---|---|---|
| `i7ie.metal-24xl` | 11 | 16 | storage |
| `i7i.metal-24xl` | 11 | 44 | storage |

`--external-share 10` (10% of the storage on external storage) shows the same
pattern: 14 and 40 hosts.

## Validation

Each run validates its input and its output. Before sizing, the export is
checked for the sheets and columns the sizer reads; a missing sheet or column is
reported and the run stops. After sizing, the result is checked for internal
consistency - every per-axis total reconciles with its parts - so a result that
is structurally valid but arithmetically wrong is caught rather than written.

The placement is checked too, because the output does not record which machines
are on which cluster. Every cluster is re-sized from its final virtual machines,
the management appliance VMs included, and must hold them within its reported
host count; each environment holds at most 32 hosts and exactly one set of
management appliances when management is deployed; every cluster meets its
minimum size and, in the pooled layout, `--max-cluster-size`; and every workload
VM is placed exactly once. A placement that fails a check is corrected and
checked again before the result is written; if it still fails, the run stops
with the problems listed and exit code 1. The output also conforms to the bundled JSON Schema
([sizer/schema/evs-sizing.schema.json](sizer/schema/evs-sizing.schema.json)).

## Configuration

Three files hold the fixed data. Every value records what it is, where the
engine uses it, and how it changes the result, so a reviewer can read a value in
context. To change a value, edit its `value` field in place; no code change is
needed.

| File | Holds |
|---|---|
| [sizer/config/constants.json](sizer/config/constants.json) | The sizing constants, such as the vSAN reserve terms, the filesystem overhead, and compression. Not exposed on the command line. |
| [sizer/config/cli-defaults.json](sizer/config/cli-defaults.json) | The default for every command-line input. |
| [sizer/config/definition.json](sizer/config/definition.json) | The catalog: Regions, the instance types each Region offers, vSAN storage policies, management footprints by VCF version, and memory tiering parameters. |

## Using the sizer with the Amazon EVS agent skill

The sizer ships two ways. On its own it is the `evs-sizer` command described
above. It is also bundled into the Amazon EVS agent skill
(`skills/amazon-evs-agent-skill/`), which runs the same command for you from a
plain-language request, maps your words to the flags above, and shows the
result. Run through the skill, the sizer still works entirely offline, with no
AWS calls. The sizer never calls AWS and never deploys anything; a sizing is a
report you review, not a deployment.
