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
principal's home**, touching nothing shared and requiring no change to any other
agent.

**Fleetix ships no agent.** It writes `~/agent` exactly once, at provision time,
as a stub that exits saying nothing is installed — and never writes it again. It
used to ship a reference agent that spoke docket's protocol, and that was fleetix
holding an opinion about work, which is the one thing this document says it does
not do.

### The stub, and what an installer replaces

| | |
|---|---|
| path | `/home/<principal>/agent` |
| mode / owner | `0700`, owned by the principal |
| unarmed marker | `# fleetix:unarmed` on line 2, for as long as nothing is installed |
| after writing | `sudo -u <principal> XDG_RUNTIME_DIR=/run/user/<uid> systemctl --user restart fleet-agent` |

That table is the whole interface. An installer does its own
`sudo install -o <principal> -g fleet -m 0700`; there is no `fleetix arm`
command, because the path *is* the API and a second way to write one file is a
second thing to keep true. Fleetix reads that file for exactly two purposes: to
report what a principal runs, and to notice the marker so an unarmed principal
reads as new rather than broken.

**What is expected of it: that it keeps running.** The unit restarts it when it
exits. To say *don't* — the configuration is wrong and starting again will not
help — exit **78** (`EX_CONFIG`), which the unit is told not to restart. The stub
does exactly that, which is why an unarmed principal sits quietly in `failed`
instead of writing to the journal every ten seconds forever.

Cadence is the agent's too. **Fleetix schedules nothing.** It once ran every
principal on a one-minute `OnCalendar`, which was an assumption that work arrives
by polling — true of one arrangement and then a rule for everybody. A program
that holds a connection, waits on a socket, or loops on its own is now equally at
home.

## The shared place

`/srv/fleet` exists for one reason: a `0700` home is unreachable from another
uid, so a fleet needs somewhere its members can read. Fleetix creates it
`root:fleet 0755` and guarantees those modes — readable by every principal,
writable by none, so nothing one principal can edit is something another
principal runs.

**Fleetix puts nothing in it.** It used to copy particular assistants' binaries
there from a hardcoded list, which is the same mistake as shipping an agent in a
different dimension. An agent installs its own runtime in its own home; if
something is large enough to be worth sharing, the operator shares it. Nothing
checks.

## What an agent may assume

- **`~/.config/fleet/env`** — its credentials, mode `0600`, owned by it, loaded
  by the unit as `EnvironmentFile`. What is in it was named at provision time;
  fleetix does not know what any of it means.
- **Its own home**, `0700`, including `~/.config`. A runtime that cannot create
  its own state directory dies at `mkdir` the first time it is given work and not
  one moment earlier, which is a failure that hides for days.
- Network access to the services it is entitled to.
- **Nothing else.** No shared filesystem beyond `/srv/fleet`, no access to
  another principal's home, no access to the operator's home. If an agent needs
  source code, it clones it into its own home like any other contributor.

That last bullet is not a limitation, it is the design. An agent that works from
a clone of its own, pushing a branch to a remote, is reviewable by `git fetch`.
An agent working in a worktree inside the operator's filesystem is reviewable only
by trusting it.

The unit supplies **no environment at all** beyond the credential file. It once
set an API url, a workspace path and a runtime — and every one of those was
fleetix deciding something for a program it does not understand. Anything an
agent needs to know, it exports in `~/agent`, which is its own.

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
