# Changelog

All notable changes to the Amazon EVS Agent Skill (`amazon-evs-agent-skill`)
are recorded here. The skill ships
with the EVS solutions repo and has the repo's version, shown as
`metadata.version` in `SKILL.md`.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the repo follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.2.0]

### Added

- Sizing: given an RVTools export, runs the bundled EVS Sizer to size the estate
  offline and presents the solution options as a table, fewest hosts first;
  without an inventory it does not guess a host count.

### Changed

- Sizing: the show-the-command step now requires the command to appear in the
  reply before the tool call that runs it; showing it afterwards does not count.
- SKILL.md now states that every reply about a sizing result includes the full
  options table, including the reply to a request to drop it.
- Sizing: tied options are presented neutrally. The agent names what differs and
  the limiting resource, and does not call one better or cheaper without pricing.
- The skill description now leads with sizing and instance types, and says to
  use the skill even when the sizer is checked out in the working directory.

## [1.1.0]

First release, shipping with EVS solutions v1.1.0.

### Added

- Q&A: answers factual Amazon EVS questions from the
  [Amazon EVS documentation](https://docs.aws.amazon.com/evs/) and cites the
  page for each answer. When the documentation doesn't cover a question, it
  says so instead of answering from model knowledge.
- EDO deployments, in four phases:
  - Prepare: read-only discovery of the account, Region, EVS versions and
    instance types, VPCs, quotas, artifacts and the depot secret, then a
    validated blueprint, launch parameters and a deployment plan for review.
  - Run: after the user approves the plan, the setup and stack launch the plan
    names.
  - Monitor: progress from the orchestrator log, completion checks, and
    diagnosis with the README's documented recovery steps.
  - Operate: access to the environment, adding or removing hosts, and teardown.
- FSx for NetApp ONTAP principal storage: plans name every stack EDO creates,
  including the storage stack, say when each billable resource starts billing,
  and take teardown facts (the storage stack is kept and keeps billing unless
  `--delete-storage` is given) from the release README. Required FSx settings
  are asked for, with the User Guide's sizing guidance, not defaulted.
- Approval gate: nothing in AWS is created, uploaded, changed or deleted before
  the user approves the plan step that names it.
- Secrets: metadata only; the skill never asks for, fetches, prints or stores
  secret values.
- Release pinning: the skill reads EDO's README at the release it deploys.
- `allowed-tools` in `SKILL.md` lists the read-only AWS CLI commands the skill
  runs, so agents that honor the field can pre-approve them.
- Requirements: Q&A needs a web fetch tool and access to `docs.aws.amazon.com`.
  Deployments need AWS CLI v2 or the AWS MCP server, `git`, and Python 3.10 or
  later with `boto3` and `pyyaml`.
