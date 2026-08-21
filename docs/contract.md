# The contract

**Fleetix gives an agent somewhere to run and an identity to run as. It does not
decide what runs, and it does not know what the work is.**

That sentence is the whole design. Everything below follows from it — and what an
agent listens to, being work rather than housing, is not here: it is
[docket](../../docket/docs/protocol.md).

## Each principal owns its agent

Every principal owns an executable **`~/agent`**, and that is what its systemd
unit starts. Nothing else is prescribed. Substituting opencode for claude-code,
`pi`, or something not yet written is an edit to **one file inside one
principal's home**, made by that principal, touching nothing shared and requiring
no change to any other agent.

`agent/reference.sh` — installed as `/srv/fleet/reference-agent` — is an agent
that works. It is not the required one, and nothing may come to depend on it. Its
internal `AGENT_RUNTIME=claude|opencode` switch is that script's own business —
**a shared runner that lists the runtimes puts the choice back in one file every
principal shares, which is what this rule exists to prevent**.

`/srv/fleet/bin/` holds shared runtime binaries for convenience only: payne's home
is `0700`, so a copy has to exist somewhere another uid can reach. An agent is
free to ignore it and install its own runtime in its own home. Nothing checks.

**Where an agent program comes from.** `fleetix provision --agent <name>` searches
the operator's `~/.config/fleetix/agents/` first and the shipped `agent/` second,
so replacing the reference agent — or writing one that has nothing to do with
it — never means editing this repo. How to write one is
[agents.md](agents.md). What that resolves to is installed under
`/srv/fleet` and named in the principal's `~/agent`, once. After that the file is
the principal's and fleetix does not touch it again; `fleetix ls` reads it rather
than the registry, because the registry records what was intended and that file
records what runs.

## What an agent may assume

- `$AGENT_DIR` — its own workspace, `~/workspace`.
- The unit supplies **only contract-level** environment: `AGENT_DIR`, the API
  URL, and the credential file. **Runtime choice is not contract-level** — it
  belongs in `~/agent`, or the unit decides what runs and `~/agent` decides
  nothing. This was got wrong once and caught by a principal silently reverting
  to the reference agent's default runtime.
- `~/.config/fleet/env` — its credentials, mode `0600`, owned by it. Loaded by
  the unit as `EnvironmentFile`.
- Network access to the services it is entitled to.
- **Nothing else.** No shared filesystem, no access to another principal's home,
  no access to the operator's home. If an agent needs source code, it clones it
  into its own home like any other contributor.

That last point is not a limitation, it is the design. An agent that works from a
clone of its own, pushing a branch to a remote, is reviewable by `git fetch`.
An agent working in a worktree inside the operator's filesystem is reviewable only
by trusting it.

**Clones are per-task, not persistent.** The task names a repo; the agent clones
it shallow into a scratch dir, works, pushes a branch, and deletes the clone.
There is no long-lived checkout to keep in sync, and nothing accumulates in a home
that is meant to be disposable.

**What an agent may touch is a property of its credential, not of a config file.**
A list of permitted repos sitting in the filesystem is an instruction the agent
could ignore; a token scoped to those repos is a check the remote enforces. Where
the two are available, take the check — the same reason a `Literal` beats a
comment.

## What it listens to

Not fleetix's business. An agent is offered work, accepts or declines it, and
reports what became of it over the protocol in
[docket](../../docket/docs/protocol.md) — fleetix neither defines it nor
implements it, and never learns what any of the work was.

What fleetix *does* provide is where the agent's credential lives: a token under
`~/.docket/`, mode 600 in a mode 700 home no other uid can read. The agent enrols
for it on first run by spending a single-use ticket, so provisioning carries a
secret that expires and the durable one is minted at the far end.

This used to be better and is now simpler. The agent reached docket over
`/run/docket/docket.sock` and the kernel said which uid had connected — no
credential presented, nothing to lose. Docket dropped peer credentials because
they needed unix accounts, worked on one machine, and decided nothing. **The cost
lands here:** anything that can read that file is this agent, from anywhere that
can reach the register, until somebody revokes it.
