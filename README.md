# Fleetix

> Fleets, with Unix.

An agent fleet where every agent is a first-class Unix principal: its own uid, its
own home, its own credential, its own systemd user manager, and its own agent.

## The claim

The emerging agent-interoperability stack — MCP, A2A, Agent Cards, DIDs and
verifiable credentials, ERC-8004 — is **attestation**. It has to be: it targets
multi-tenant environments where nobody owns the kernel. An Agent Card *says* what
an agent may do, and nothing stops it doing otherwise.

On a machine you own, some of that stops being an assertion. **A uid enforces what
an agent can reach** — another agent's home, the operator's files, its neighbour's
credential — and journald produces provenance the agent did not write. That second
half matters more than it sounds: an agent's activity log, written by the agent,
is not evidence about that agent. `journalctl _UID=40001` is.

What a uid does *not* do here is authenticate. It used to: an agent reached
[docket](../docket) over a unix socket and the kernel said which uid had
connected, with no credential presented and nothing to steal. Docket dropped that
— peer credentials needed unix accounts, worked on one machine, and decided
nothing — so an agent now holds a token like any other client. The uid still
decides who can *read* that token, which is not the same claim and is worth
making accurately.

Fleetix gives each agent a Unix account and gets out of the way. It does not hold
what anyone owes anyone else, and it does not know what any agent runs.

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
  credentials in its own file, and a `systemctl --user` instance of its own.
- **Starts it when the machine starts**, and starts it again if it stops. That is
  the whole of fleetix's involvement in when anything runs.
- **Leaves `~/agent` to whoever installs one.** Fleetix writes it once, as a stub
  that says nothing is installed, and never touches it again.
- **Shows you the fleet** — one command over the registry, `passwd` and each
  principal's own user manager, because none of them knows enough alone.

## What fleetix is not

- **Not an orchestrator.** No routing, no scheduling at all, no supervision
  beyond systemd restarting what stopped. Nothing here decides which agent does
  what, or when.
- **Not an agent, and not a home for one.** Fleetix shipped a reference agent
  once. It spoke docket's protocol, assumed work was a wild-life task, and
  assumed the way to find work was to poll — three opinions about work living in
  the layer that claims to have none. Docket's harness has them now, where they
  can be argued with.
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
fleetix ls [--watch] [--json]   the fleet: what runs, whether it is up, how often it restarts
fleetix show <name>             one principal: row, agent, unit, journal
fleetix logs <name> -f          journalctl _UID=<uid>
fleetix doctor                  the checks below

fleetix provision <name> --secret NAME=SECRET [--description "…"] [--plan]
fleetix apply <name> [--plan]    converge its home to what is declared for it
fleetix retire <name> [--purge-home]
fleetix restart|pause|resume|edit <name>
fleetix rewrite-home|rewrite-unit [<name>…]
```

A freshly provisioned principal is **unarmed**: it has a uid, a home, its
credentials and a unit that comes up at boot, and `~/agent` is a stub that exits
saying nothing is installed. Installing an agent is a separate, deliberate step,
and `ls` says plainly which principals are waiting for one.

`fleetix ls --json` is the join key for anything that knows about work. Fleetix
does not: ask whatever the agent talks to.

Operating it needs no `sudo`. A principal's unit sets `NoNewPrivileges`, so an
agent that manages the fleet cannot use `sudo` at all — it can only ask something
that already is privileged. `fleetixd` is that: socket-activated, root for one
request, seven verbs (`provision`, `secrets`, `pause`, `resume`, `restart`,
`retire`, `doctor`), none of which takes a command or knows what a harness is. Membership
of `fleet-ops` is the whole authority, and secrets cross it as *names*, so a
caller can furnish a credentialed principal while holding no credential.

Furnishing one is file work: `fleet-ops` reaches every home by ACL, and
`fleetix apply` converges a home to what is declared for it in
`/srv/fleet/declared/<name>/`. Anything that must run *as* the principal —
installing its runtime, priming a cache — goes in `~/agent`, which its unit
already runs as it.

`fleetix doctor` checks what has actually gone wrong here, not a generic
checklist: a retired Wild PC job re-armed by a later `apply`, a registry that
disagrees with `passwd`, a uid about to be reused, an isolation claim nobody
re-tested, a home whose `.config` its own principal cannot write, an agent
restarting more than it is running.

Two things it will not do. It never frees a uid — there is no flag, and `retire`
sets `valid_to` and keeps the row. And it never invents what an agent runs: `ls`
reads `~/agent`, because that file is the principal's and whoever armed it wrote
it.

## The repo

| path | what |
|---|---|
| `src/fleetix/` | the CLI: registry, provisioning, the join, the checks |
| `docs/uid-policy.md` | why uids are never reused, and the allocation rule |
| `docs/contract.md` | what a principal may assume; the `~/agent` stub an installer replaces |
| `docs/agents.md` | what a home has to give a runtime before anything will start |
| `docs/cli.md` | the command reference |

There is no `agent/` directory. That is the point of the last two months of it.

## The fleet

The repo is code. The fleet is on the box, in the ordinary places:

| path | what |
|---|---|
| `/var/lib/fleetix/principals.yaml` | the registry — every principal ever allocated, including retired ones |
| `~/.config/fleetix/config.toml` | the operator's settings; `/etc/fleetix/config.toml` may set machine defaults |
| `/srv/fleet/` | somewhere every principal can read, because a `0700` home is unreachable from another uid. Fleetix owns its modes and puts nothing in it |
| `/home/<name>/` | the principal's own |

That split is the point. A uid is a fact about this machine, not a preference of
one account, so the registry is machine state and not a dotfile. Cloning fleetix
somewhere else should get you a program, not somebody else's three principals.

## Layout of a principal's home

```
/home/<name>/
  agent                  the executable its unit starts — the principal's own
  .config/fleet/env      its credentials, 0600, its own
  .config/systemd/user/  fleet-agent.service
```

Home is `0700`: no principal may read another's, and the operator cannot read one
without `sudo`. `~/.config` is the principal's too — a runtime that cannot create
its own state directory dies at `mkdir` the first time it is given work, and not
one moment earlier.

Anything else in there was put there by whoever armed it.

## Status

Three principals with their own uids — `researcher` (40001), `planner` (40002),
`coder` (40003) — all **armed** with docket's harness, each running a different
assistant: `amplifier-agent`, `claude-code` and `claude-coder` respectively. Each
`~/agent` is the standard loop `install.sh --arm` writes, and `fleetix ls` reports
them as `custom`, because what a principal runs is read from its own file rather
than assumed.

`fleetix ls` is the live answer and this paragraph is not; it was wrong for two
months after the three were armed. Prefer the command.

40004 and 40005 are spent: throwaway `probe` and `probe2`, provisioned and
retired the same day to exercise the provisioner end to end. Their rows stay and
neither uid will ever be handed out again, which is the policy behaving as
written rather than an accident — `next_uid` is 40006.

```bash
uv sync && uv run fleetix init    # adopt an existing principals.yaml
uv run pytest -q
fleetix ls
```
