# Fleetix

> Fleets, with Unix.

An agent fleet where every agent is a first-class Unix principal: its own uid, its
own home, its own credential, its own systemd user manager, and its own agent.

## The claim

The emerging agent-interoperability stack — MCP, A2A, Agent Cards, DIDs and
verifiable credentials, ERC-8004 — is **attestation**. It has to be: it targets
multi-tenant environments where nobody owns the kernel. An Agent Card *says* what
an agent may do, and nothing stops it doing otherwise.

On a machine you own, that inverts. **A uid enforces what those protocols can only
assert**, and journald produces provenance the agent did not write. That matters
more than it sounds: an agent's activity log, written by the agent, is not
evidence about that agent. `journalctl _UID=40001` is.

Fleetix gives each agent a Unix account and gets out of the way. It does not
hold what anyone owes anyone else.

## Four layers, and which ones are here

| layer | question | where |
|---|---|---|
| **identity** | who is this actor | **fleetix** — a uid, bound to a principal id |
| **authority** | what may they do, on whose behalf | **fleetix** — file modes, group, credential scope |
| **enforcement** | what can they in fact touch | **the kernel** — fleetix arranges it |
| **commitment** | what is owed, by when, and what survives a refusal | **elsewhere** — see below |

The first three are older and better solved than anything anyone is building
today. The fourth has no standard at all: every protocol from iTIP (1998) through
FIPA, WS-HumanTask and A2A standardises *who holds the work and whether they took
it*, and none carries what is owed or what becomes of the obligation when the
holder declines. That gap is real work and it is **not** fleetix's job.

## What fleetix does

- **Allocates a principal** — uid from a never-reused range, home, group,
  credential in its own file, and a `systemctl --user` instance of its own.
- **Defines the contract** an agent listens to and reports through
  (`docs/contract.md`).
- **Keeps the agent substitutable.** Each principal owns `~/agent`. Swapping
  opencode for claude-code, `pi`, or anything else is an edit to one file inside
  one principal's home, touching nothing shared.
- **Shows you the fleet.** One `fleetix` command joins the four things that know
  something — the registry, `passwd`, each principal's own user manager, and the
  register — because none of them knows enough alone.

## What fleetix is not

- **Not an orchestrator.** No routing, no scheduling beyond a timer, no
  supervision beyond systemd. Nothing here decides which agent does what.
- **Not the commitment layer.** Obligations, deadlines, declines and
  accountability belong to [docket](../docket), which is where the protocol an
  agent speaks is defined too.
- **Not dependent on Wild PC.** Wild PC is a tool for authoring and running your
  own software; agents that were Wild PC jobs *leave* that system when they get
  their own uid, because a systemd user unit cannot set `User=`.

  **Leaving means retiring the manifest, not disabling the unit.** The three old
  agent jobs were disabled when the agents moved. A later `wildpc apply`
  reconciled from the manifests, which were still on disk, and re-armed the
  timers — so both runners polled at once. The old runner then hit an endpoint
  that had since been retired, got a 404, and sized the response with
  `jq length`: on the body `{"detail":"Not Found"}` that is **1**, so it believed
  it had work forever and ran its model every 60 seconds against a phantom.
  Caught after four runs; the manifests and rendered units are in
  `~/.wildpc/backups/retired-agent-jobs-20260821/`.

  Two things worth not rediscovering. A declarative system undoes an imperative
  `disable`, so retire the declaration. And an error body is a value — a length
  check on a response nobody inspected will happily count a 404 as one item of
  work.

## The CLI

```bash
fleetix ls [--watch]      the fleet: agent, state, last run, inbox
fleetix show <name>       one principal: row, agent, unit, inbox, journal
fleetix logs <name> -f    journalctl _UID=<uid>
fleetix inbox [name]      what the register says it has been offered and taken
fleetix doctor            the checks below

fleetix provision <name> --secret <SECRET> --party <person-id> [--plan]
fleetix retire <name> [--purge-home]
fleetix run|pause|resume|edit <name>
fleetix sync              reinstall the shared parts
```

`fleetix doctor` checks what has actually gone wrong here, not a generic
checklist: a retired Wild PC job re-armed by a later `apply`, a shared runner left
installed, a registry that disagrees with `passwd`, a uid about to be reused, an
isolation claim nobody re-tested, an agent that stopped ticking and told only
`journalctl`.

Two things it will not do. It never frees a uid — there is no flag, and `retire`
sets `valid_to` and keeps the row. And it never invents what an agent runs:
`ls` reads `~/agent` rather than the registry's prose, because the principal owns
that file and may have changed it.

## The repo

| path | what |
|---|---|
| `src/fleetix/` | the CLI: registry, provisioning, the join, the checks |
| `agent/reference.sh` | an agent that works. Not the required one. |
| `agent/docket.sh` | the inbox library both agents source |
| `docs/uid-policy.md` | why uids are never reused, and the allocation rule |
| `docs/contract.md` | what a principal may assume; why `~/agent` is its own |
| `docs/agents.md` | writing an agent — Claude Code, opencode, pi, OpenClaw, Amplifier Agent |
| `docs/cli.md` | the command reference |

## The fleet

The repo is code. The fleet is on the box, in the ordinary places:

| path | what |
|---|---|
| `/var/lib/fleetix/principals.yaml` | the registry — every principal ever allocated, including retired ones |
| `~/.config/fleetix/config.toml` | the operator's settings; `/etc/fleetix/config.toml` may set machine defaults |
| `~/.config/fleetix/agents/` | the operator's agent programs, searched before the shipped ones |
| `/srv/fleet/` | the shared parts — a `0700` home is unreachable from another uid |
| `/home/<name>/` | the principal's own |

That split is the point. A uid is a fact about this machine, not a preference of
one account, so the registry is machine state and not a dotfile. Cloning fleetix
somewhere else should get you a program, not somebody else's three principals.

## Layout of a principal's home

```
/home/<name>/
  agent                  the executable its unit starts — the principal's own
  workspace/             where it works ($AGENT_DIR)
  .config/fleet/env      its credentials, 0600, its own
  .config/systemd/user/  fleet-agent.{service,timer}
```

Home is `0700`: no principal may read another's, and the operator cannot read one
without `sudo`.

## Status

All three principals have their own uid — `researcher` (40001),
`planner` (40002), `coder` (40003). Nothing runs as `payne` any more.

40004 is spent: a throwaway `probe` principal, provisioned and retired the same
day to exercise the provisioner end to end. Its row stays in the registry and its
uid will never be handed out again, which is the policy behaving as written
rather than an accident.

```bash
uv sync && uv run fleetix init    # adopt an existing principals.yaml
uv run pytest -q
fleetix ls
```
