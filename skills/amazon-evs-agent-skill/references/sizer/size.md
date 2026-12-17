# Size a VMware estate for Amazon EVS

Use this when the user wants to size a VMware estate for Amazon EVS from an
RVTools export, read a sizing result, or change a sizing input and re-size.
Follow the rules in [SKILL.md](../../SKILL.md).

The sizer runs offline. It makes no AWS call, needs no credentials, and reads no
account, so no discovery, credentials, or release-selection step applies to
sizing: run the sizer directly.

This includes Region and version availability as it affects a sizing: the sizer's
own catalog knows which instance types each Region offers and which VCF versions
exist, and a run reports them, so produce a sizing offline from the catalog and
never run an `aws` command to size. The catalog is a planning snapshot that can lag
the service, so a standalone availability question that is not part of a sizing
(for example "is this type offered in that Region today") belongs to the official
sources in [knowledge.md](../knowledge.md) and `aws evs get-versions`, not the
catalog.

## The sizing references

Read this page first, then the one for the sub-task:

| Sub-task | Read |
|---|---|
| Turn a plain-language request into the right flags | [intents.md](intents.md) |
| Look up a flag, its values, default, and effect | [parameters.md](parameters.md) |
| Read a result and present it to the user | [output.md](output.md) |
| Change a value that is not a flag (an overhead, a per-host spec, a footprint) | [config-changes.md](config-changes.md) |
| See a worked end-to-end example for an intent | [recipes.md](recipes.md) |

The full tool documentation is the sizer's own `README.md` under
`Plan/EVS-Sizer/`; each config value is documented inline in the config files
under `Plan/EVS-Sizer/sizer/config/`.

## Recognize the request

Treat any of these as a sizing request, even in plain language:

- "Size my environment." / "How many hosts do I need for `<file>.xlsx`?"
- "Run the sizer on this RVTools export." / "What EVS hosts fit this estate?"
- "Size it per cluster." / "What if I combine everything into one cluster?"
- "Re-size with 1:1 memory / FTT:2 / memory tiering on / clusters of 8 hosts."
- "Change the vSAN overhead to 30% and size again." (a config-value change; see
  [config-changes.md](config-changes.md))

The only input the sizer cannot default is the RVTools file path. If the user
names a path, use it. If they ask to size without one, ask for the `.xlsx` path
and nothing else. Every other input has a safe default; do not ask about inputs
the user did not raise. See [intents.md](intents.md) for mapping the request to
flags, and for the case where the user keeps the sizing conceptual with no file.

## Act on every run

Follow this order each time, so the user sees the action before it happens:

1. **Map the request to flags.** Set only the flags the user implied; leave the
   rest to the tool's defaults. See [intents.md](intents.md) and
   [parameters.md](parameters.md).
2. **Show the command.** Print the exact `evs-sizer` command in a code block and
   say in one line what it does, before running it. Write this as text in your
   reply first, and only then call the tool that runs it. Showing the command
   after the run, or only in your final summary, does not count. This applies to
   every run, including re-runs and the first run of a session.
3. **Run it** by name, with the sizer's virtual environment active.
4. **Show the result.** The sizer prints a table of the solution options (fewest
   first) and writes the full JSON to a file (a timestamped file in the working
   directory when no `-o` is given). Present every solution option as a table (not
   just one), highlight the fewest-host option and its total, give the per-cluster
   summary for it, name the file it wrote, and do not paste the whole JSON. See
   [output.md](output.md).

This show-then-run-then-show pattern is required for every sizing command and
every config change. Claim only a result you actually ran and read, as SKILL.md
requires; never state a host count you did not produce from a run.

## Locate the sizer

If the sizer is already installed, use it directly: when the environment variable
`EVS_SIZER_BIN` names an existing `evs-sizer` executable, run that and skip the
setup steps below. Everything else in this guide -- flags, output, and the
show-then-run-then-show loop -- is identical.

Otherwise the sizer ships inside this repository, so the user runs the skill from
within a clone of it, from any directory. Resolve the repository root and use the
sizer under it:

```
git rev-parse --show-toplevel
```

The sizer is under `<root>/Plan/EVS-Sizer`. Set it up once -- create its virtual
environment and install the `evs-sizer` command into it in editable mode, so a
later change to a config value takes effect on the next run:

```
python3 -m venv "<root>/Plan/EVS-Sizer/.venv"
"<root>/Plan/EVS-Sizer/.venv/bin/pip" install -e "<root>/Plan/EVS-Sizer"
```

If the machine is offline and `pip install` cannot reach a package index, the
sizer's only runtime dependency is `openpyxl`: if it is already importable, run
the sizer as a module from the package directory instead -- from
`<root>/Plan/EVS-Sizer`, run `python3 -m sizer ...` -- or reuse an existing
`.venv` that already has `evs-sizer` installed. The flags and output are identical.

Run the sizer by its full path inside that virtual environment, which needs no
shell activation: `"<root>/Plan/EVS-Sizer/.venv/bin/evs-sizer" ...`. The sizer
examples elsewhere in this guide write `evs-sizer` for brevity; invoke that same
`.venv/bin/evs-sizer` path (or `EVS_SIZER_BIN`).

If `git rev-parse` (run from the current directory) does not resolve a checkout
that contains `<root>/Plan/EVS-Sizer` -- for example the skill was copied or
symlinked into a personal skills folder and the shell is in an unrelated directory
-- resolve the repository from this skill file's own location instead: its real
path is under `skills/amazon-evs-agent-skill/` in the checkout, so its ancestor is
the repository root. If neither the current directory nor the skill's own location
is inside a checkout that contains `Plan/EVS-Sizer`, tell the user the sizer runs
only from a clone that contains it (or with `EVS_SIZER_BIN` set to an installed
`evs-sizer`), and stop.
