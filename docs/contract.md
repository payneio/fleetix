# The contract

**Fleetix defines what an agent listens to and how it reports. It does not define
what runs.**

That sentence is the whole design. Everything below follows from it.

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

## What it listens to — today

Provisional, and inherited rather than designed:

| | |
|---|---|
| poll | `GET /tasks/mine`, `GET /requests/inbox` |
| take | `POST /tasks/{id}/claim` (atomic; 409 if held) |
| report | `PATCH /tasks/{id}` |

This is a bespoke work queue. It says who is holding a task and nothing about what
is owed, so an agent that stops has no way to say "I decline" and no way for the
obligation to outlive its refusal.

## What it should listen to

**The assignment loop** — specified in
`/data/repos/wild-life/docs/assignment.md`:

```
offered → accepted → delivered → settled
   ├─ countered      └─ returned ─┘
   ├─ declined
   ├─ withdrawn
   └─ redirected
```

An agent receives an **offer** and accepts, counters, or declines. It performs. It
**delivers**. The requester **settles**. A decline ends the assignment and never
the commitment.

Two things follow, and they are the reason this is worth the change:

1. **A human delegate and an agent are in the same conversation.** No live
   protocol does this — A2A's human-facing states are `input-required` and
   `auth-required`, where the person is an *interrupt*, not a party.
2. **Substitutability becomes real.** "Speaks the fleetix contract" is a property
   of a documented protocol rather than of a shared shell script, so an agent is
   interchangeable regardless of what is inside it — including one that is a
   person.

The loop maps outward to iCalendar `VTODO`/iTIP for humans and A2A for agents,
losing the same three states in both directions (`settled`, `returned`,
`redirected`), which is the gap named in the README.

## Chains

An agent may hand work on (S48, `wild-life/docs/scenarios.md`). Two rules hold
however long the chain gets:

- **Accountability does not move.** It is fixed at the head.
- **Authority does not outlive its grant.** A subcontracted principal holds
  authority derived from its delegator's, not one of its own — so withdrawing the
  first leaves nothing downstream still working.

Neither is enforced yet. Both are testable the day a principal is provisioned by
another principal rather than by the operator.
