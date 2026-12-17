# Worked sizing examples

End-to-end examples, one per common intent. Each shows the plain request, the
command it maps to, and what to read from the result. Read [size.md](size.md),
[intents.md](intents.md), and [output.md](output.md) first. The commands assume
the sizer's virtual environment is active and use the committed samples:
`Plan/EVS-Sizer/samples/sample-rvtools.xlsx` (`$F`) for the pooled examples, and
`Plan/EVS-Sizer/samples/sample-source.xlsx` (`$S`) for the source-layout examples,
whose clusters (Production, Analytics, and Web) each fit within 32 hosts.
Substitute the user's own path.

Replace `$F` and `$S` with the RVTools path in each command.

## 1. How many hosts, all pooled

> How many EVS hosts do I need for my RVTools file?

```
evs-sizer "$F"
```

The default layout is pooled, so this packs every machine into clusters of at
most 16 hosts and packs the clusters into environments. Present all the
solution options as a table, then highlight the fewest-host option's hosts,
limiting resource, and utilization, and name the JSON file the run wrote. For the
committed sample the pooled estate binds on memory.

## 2. Per cluster, with the pooled comparison

> Size it cluster by cluster.

```
evs-sizer "$S" --cluster-layout source
```

Report one line per cluster, then the `pooledComparison` total so the user sees
both. Each cluster reserves one host, so the layout with fewer clusters reserves
fewer hosts: pooling small clusters into larger ones can lower the count, and
dividing a large pool into 16-host clusters can raise it. A source cluster that
needs more than 32 hosts of a type cannot be sized on that type; relay the reason
and suggest the pooled layout.

## 3. Only some clusters

> Just size the Production and Analytics clusters.

```
evs-sizer "$S" --cluster-layout source --cluster Production --cluster Analytics
```

An unknown cluster name is rejected; if that happens, show the message and the
cluster names the inventory actually has.

## 4. No management domain

> We already run VCF management, so don't size the appliances.

```
evs-sizer "$F" --management-deployment-model none
```

No management footprint is added. Use none only when the customer already runs VCF
management (bring-your-own); for a greenfield build EVS still deploys management,
so none understates the host count and the customer should stay on simple or ha.
With a tiny workload the result may fall to the per-configuration minimum host
count, held there by the floor rather than by the reported CPU or memory demand.

## 5. Plan for a target CPU density

> Plan for 4:1 CPU consolidation.

```
evs-sizer "$F" --cpu-overcommit 4:1
```

This overrides the measured ratio with a planning density. It only moves the host
count if CPU is the limiting resource; if memory binds, call that out and point
at the memory knobs instead.

## 6. No memory overcommit

> Size it with no memory overcommit.

```
evs-sizer "$F" --memory-overcommit 1:1
```

1:1 is the default and plans for no memory overcommit. The fixed 80 percent memory
utilization assumption still applies, so at 1:1 the sizer plans physical memory for
80 percent of the configured workload memory; say so in the summary. A ratio above
1:1 (for example 1.25:1) lowers memory demand and the host count when memory is the
limit.

## 7. Move storage to external storage

> Move half the storage to FSx.

```
evs-sizer "$F" --storage-layout supplemental --external-share 50
```

`--external-share` is optional for `supplemental`: omit it and capacity beyond the
vSAN pool spills to external automatically. For all storage on vSAN, use
`--storage-layout local`; for all storage external, use `--storage-layout diskless`
instead. The option reports the external capacity and
shows no storage utilization for externally stored data.

## 8. More protection on one cluster

> Use FTT:2 RAID-6 on the Production cluster only.

```
evs-sizer "$S" --cluster-layout source --vsan-storage-policy Production=ftt2-raid6
```

Per-cluster policy works only in the source layout. More protection raises the
host count when storage is the limit; if storage is not binding, say so.

## 9. Memory tiering (off by default)

Memory tiering is off by default, so a normal run does not include it. To turn it
on everywhere:

> Size it with memory tiering on.

```
evs-sizer "$F" --memory-tiering all
```

Tiering raises usable memory per host, so turning it on lowers the count when
memory binds. To tier only one cluster in the source layout, name it, for example
`evs-sizer "$S" --cluster-layout source --memory-tiering Production`.

## 10. Set the maximum cluster size

> Size it pooled with clusters of at most 8 hosts.

```
evs-sizer "$F" --cluster-layout pooled --max-cluster-size 8
```

The pooled layout packs the virtual machines into clusters of at most
`--max-cluster-size` hosts (16 by default), each with its own reserved host, and
packs the clusters whole into 32-host environments with one set of management
appliances per environment. The option reports the cluster count and the maximum;
surface both in the summary. `--max-cluster-size` accepts 1-32; a value above 32 is
rejected (not clamped), since an EVS environment holds at most 32 hosts. The source
layout keeps each source cluster whole and rejects the flag. Relay a rejection's
error and corrected command rather than retrying.

## 11. Choose where the JSON is written

> Save the sizing to a file.

```
evs-sizer "$F" -o sizing.json
```

Every run already writes the full JSON to a file and prints a table to the
terminal; `-o` just chooses the path. With no `-o`, the JSON is written to a
timestamped file in the current directory and its path is printed. Name the file
in your summary rather than pasting the JSON.

## 12. A config-value change

> Change the system memory overhead to 20% and size again.

This is not a flag; it is a one-line edit to `constants.json`. Follow
[config-changes.md](config-changes.md): show the file, key, and current value;
confirm; edit only the `value`; re-run; and show the before and after (for the
sample at defaults, 40 to 48 hosts pooled). Offer to revert.
