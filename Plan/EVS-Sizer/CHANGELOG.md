# Changelog

All notable changes to the Amazon EVS Sizer are recorded here. The format
follows Keep a Changelog, and the version follows the repository version.

## [Unreleased]

## [1.2.0]

### Added
- First release of the Amazon EVS Sizer: reads an RVTools export of a vSphere
  estate and writes a reproducible JSON sizing, entirely offline, listing per
  cluster how many Amazon EVS hosts of each instance type carry the workload, the
  limiting resource, projected utilization, and the Consumed, Reserved, and Free
  breakdown for cores, memory, and storage.
- Pooled and source cluster layouts, packed into EVS environments of at most 32
  hosts with one set of management appliances per environment. The pooled layout
  packs the virtual machines into clusters of at most `--max-cluster-size` hosts
  (16 by default), each filled before the next, and packs the clusters whole into
  environments. The source layout keeps each source cluster whole, packs the
  clusters into environments, and adds a pooled comparison; a source cluster that
  needs more than 32 hosts of an instance type is reported unsizeable on that type.
- After placement, every cluster is re-packed with its final virtual machines,
  the management appliance VMs included, and checked: each cluster holds its
  machines within its host count and meets its minimum and maximum, each
  environment holds at most 32 hosts and exactly one set of management
  appliances, and every workload VM is placed exactly once. A placement that
  fails the check is corrected and checked again before the result is written;
  one that still fails stops the run with the problems listed.
- Host counts from bin packing virtual machines onto hosts by cores and memory,
  plus the N+1 vSphere HA reserved host, so counts reflect how machines fit
  rather than only aggregate demand.
- A sourced vSAN ESA capacity model: usable capacity is raw less global metadata,
  the per-host and per-drive operations reserve, and a host-rebuild reserve, with
  adaptive RAID-5/RAID-6 by cluster size, compression, and the log-structured
  filesystem overhead, sized across all hosts in the cluster.
- Storage layouts: supplemental (default; vSAN primary with overflow to FSx for
  NetApp ONTAP), local (all vSAN), and diskless (all external), with external
  capacity reported.
- Optional memory tiering (off by default): raises usable memory on local-NVMe
  hosts and removes the tier's NVMe drives from vSAN capacity.
- VCF management appliances sized as individual VMs from the Broadcom VCF Planning
  and Preparation Workbooks and charged once per EVS environment.
- Six EVS instance types (`i4i.metal`, `i7i.metal-24xl`, `i7i.metal-48xl`,
  `i7ie.metal-24xl`, and the FSx for NetApp ONTAP types `r7i.metal-24xl` and
  `r7i.metal-48xl`) with per-Region availability filtering; measured CPU overcommit
  with a planning-ratio fallback; a `--cluster` filter; and per-cluster vSAN storage
  policy and memory tiering.
- Input and output validation on every run, a versioned JSON schema, and three
  documented config files: the sizing constants, the command-line defaults, and
  the catalog of Regions, instance types, storage policies, management appliances,
  and memory tiering. A non-finite or zero-denominator overcommit ratio and an
  empty or malformed RVTools sheet are rejected with a clear message.
- When no instance type can size the estate (on each type, a virtual machine is
  larger than a single host, a source cluster needs more than 32 hosts, or a pooled
  cluster cannot be held within `--max-cluster-size`), the run reports the reason
  per type and writes no sizing, rather than returning an impossible host count.
