# Change a sizing value

When the user wants to change an input or assumption that is not a flag, decide
which kind it is and act accordingly. Read [size.md](size.md) first. Each value
is documented inline in the config files under `Plan/EVS-Sizer/sizer/config/`
(its description, where it is used, and its effect).

## Flag or file?

- **A value exposed as a flag** (Region, cluster layout, management model and
  size, overcommit ratios, storage layout, vSAN policy, memory tiering, maximum
  cluster size (pooled layout only), include-inactive, max-options): just add the
  flag and re-run. No file
  edit. See [parameters.md](parameters.md) and [intents.md](intents.md).
- **A value only in the config files**: this is an edit to a `value` field in
  `Plan/EVS-Sizer/sizer/config/<file>.json`. The three files are:
  - `constants.json`: the fixed sizing methodology values, such as the vSAN ESA
    overhead, slack, compression, CPU and memory utilization factors, system
    memory overhead, reserved hosts per cluster, maximum VMs per host, the
    minimum hosts per configuration, and the auto policy threshold.
  - `definition.json`: the catalog, such as the per-host instance-type specs, the
    management footprints by VCF version, the memory tiering factor, the vSAN
    policy multipliers, and the Region-to-instance-type map.
  - `cli-defaults.json`: the default for a flag, when the user wants to change the
    default rather than pass the flag each run.

These two config files carry a header comment saying they hold internal platform
reference data and are not intended to be edited by customers. Treat an edit as a
deliberate, confirmed change to the methodology, not a routine knob.

## Edit a config value

1. **Find and show.** Find the value in the config file (each entry documents its description, use, and effect). Show
   the user the exact file, the key, and the current value, and state the single
   `value` you will change it to and how it affects the result (which axis it
   moves and in which direction).
2. **Confirm before editing.** The change persists in this checkout and affects
   every later sizing, so get the user's agreement first. Edit only the `value`
   field; never change code, the engine, or the surrounding documentation in the
   file.
3. **Re-size and compare.** Re-run with the show-then-run-then-show pattern and
   show the new result against the previous one, for example "memory overhead 5%
   to 20%: 40 to 48 hosts." Offer to revert the edit.

Only the `value` changes. The sizer reads the edited file on the next run when it
is installed from source in editable mode (`pip install -e`, as [size.md](size.md)
sets up); a non-editable install reads a copied config, so reinstall after editing.

## Keep the methodology intact

- Change one value at a time so its effect is visible, unless the user asks for a
  set of related changes together.
- Do not invent a value. If the user wants a value "that is right" without giving
  one, say what the value controls and ask for the number; do not pick one.
- A value that the documentation marks as not read by any live calculation (for
  example a latent metadata field) will not move the result; say so rather than
  editing it to no effect.
- If the user wants the change to be the new default for every run rather than a
  one-off, that is the matching key in `cli-defaults.json`; confirm which they
  mean.

## Where a change persists

In a source checkout all three config files are editable. A methodology or catalog
change edits `constants.json` or `definition.json`, confirmed and reverted as
above. This is where manual and agentic config edits apply.

To make a flag default persist across runs (rather than passing the flag each
time), set it in an external cli-defaults file: a JSON object of `{ "<flag-key>": value }` (for
example `{"memoryTiering": "off", "region": "eu-west-1"}`) at
`~/.config/evs-sizer/cli-defaults.json` (or `%APPDATA%\evs-sizer\cli-defaults.json`
on Windows), or any path named by `$EVS_SIZER_CONFIG`. Only cli-defaults keys are
accepted; a constants or catalog key there is rejected, so it can never change the
methodology. Confirm before writing it, since it changes every later run; a CLI
flag still overrides it for a single run.
