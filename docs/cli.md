# The CLI

**Fleetix gives an agent somewhere to run and an identity to run as. The CLI is
how the operator arranges that and how they see what came of it.**

Three things on this box know something about a principal and none of them knows
enough alone: the registry says what was intended, `passwd` says what exists, and
each principal's own systemd user manager says whether it is running. Every
command below reads the same join.

What an agent is *doing* is not here and cannot be — fleetix does not know what
work is. `fleetix ls --json` is the key to join on; ask whatever the agent talks
to for the rest.

## Setup

```bash
uv sync
uv run fleetix init          # creates /var/lib/fleetix and ~/.config/fleetix
uv run fleetix ls
```

`init` adopts an existing `principals.yaml` if it finds one in the working
directory, and creates `/srv/fleet` with the modes fleetix guarantees. It is
idempotent and never overwrites a registry.

## Looking

| command | what |
|---|---|
| `fleetix ls [--watch] [--all] [--json]` | one row per principal: what it runs, whether it is up, how long for, how often it has restarted |
| `fleetix show <name>` | the row, the credential *names*, what `~/agent` runs, the unit, the last ten journal lines |
| `fleetix logs <name> [-f] [-n N]` | `journalctl _UID=<uid>` — provenance the agent did not write |
| `fleetix doctor` | see below |

The journal needs only the `adm` group. Whether an agent is running needs
nothing: `ls` reads it from the kernel — the unit's cgroup, and `/proc` for what
it runs and since when — which every uid can see. Anything that looks *inside* a
home, or asks a principal's own user manager, needs `sudo`, because the home is
`0700` and the operator not being able to read it by accident is the property the
design is built on.

**Without `sudo`, `ls` shows less, never something false.** A shell with
`no_new_privs` set — an agent's sandbox, typically — cannot use `sudo` at all.
`ls` used to treat every failed inspection as "nothing there" and listed live
agents as `stopped`. Now it says once, on stderr, that `sudo` is unavailable and
why; liveness still comes from the kernel; restarts and anything else it could
not read show as `?` (`null` in `--json`, with `"inspected": false`). Why a
stopped agent stopped comes from the record its unit writes on every stop (see
`state_dir` below), so `failed`, `stopped` and `unarmed` stay distinguishable.
`doctor` refuses outright without `sudo` rather than report checks it could not
make.

When it is running, `ls` names what the process actually is. When it is not, it
reads what each `~/agent` execs, and reports **`unarmed`** when it
finds fleetix's own stub still there. The registry cannot answer this: it records
what was intended at provision time, and that file is the principal's, written by
whoever installed an agent. Showing the registry would be showing a wish.

A principal whose stub is intact sits in `failed` as far as systemd is concerned
— the stub exits 78 on purpose. `unarmed` outranks that, because reporting the
absence of an agent as a broken one is not useful.

## Changing

| command | what |
|---|---|
| `fleetix provision <name> --secret NAME=SECRET ... [--principal-id <id>] [--restart-sec N] [--scratch] [--plan]` | a uid, a subordinate id block, a home, credentials, a unit, an unarmed stub, and the registry row — written only once the account exists. `--scratch` for a throwaway: retiring it purges it |
| `fleetix retire <name> [--purge-home]` | stops it and sets `valid_to`. The uid stays held until a purge |
| `fleetix purge <name> [--delete-leftovers \| --chown-leftovers USER:GROUP]` | removes everything that carries a retired principal's ids (account, home, group, subordinate ids, ACL entries, files in scratch space) and frees its uid after the quarantine. Files it left anywhere else stop it, unchanged, until you say what to do with them. See `uid-policy.md` |
| `fleetix who <uid> [--at YYYY-MM-DD]` | who has held a uid, and when — how a journal line or a file is attributed once uids are reused |
| `fleetix restart <name>` | start `~/agent` again — after installing one, or to pick up an edit |
| `fleetix pause` / `resume <name>` | off and on, across reboots; account and credential untouched |
| `fleetix edit <name>` | `$EDITOR` on its `~/agent`, as that principal |
| `fleetix rename <old> <new>` | change the label; **the uid does not move** |
| `fleetix rewrite-unit [<name>...]` | today's unit over an old one (all active principals if none named), keeping its `RestartSec`; reloads without restarting the agent |

`--secret` is `NAME=SECRET`: the variable the agent reads, and the secret it is
fetched from. Give one name when they are the same. Both are recorded, so the
registry answers "what can this reach" and "where do I rotate it" — it answered
neither while the variable name was hardcoded.

`provision` checks everything it can before it takes a uid — the name is free,
every named secret reads back non-empty — because a uid spent on a run that
failed at step three is spent forever. `--plan` prints the steps and changes
nothing.

It also waits for the principal's user manager before enabling the unit, and then
reads back what `enable` actually did. `loginctl enable-linger` returns before
`/run/user/<uid>` exists, and `systemctl --user enable` reports a missing bus and
exits 0 — so without both steps a principal ends up provisioned, lingering,
credentialed and never once started. That is what happened the first time this
was run, and `fleetix ls` is what said so.

`--principal-id` is the identity this uid is a binding of. Fleetix records it and
does nothing else with it: whether anything else in the world recognises that
identity, and how, is not fleetix's question.

**Provisioning does not give you a working agent**, and is not meant to. It gives
you an account with `~/agent` stubbed; installing something there is the next,
separate step. See [agents.md](agents.md) and
[contract.md](contract.md#the-stub-and-what-an-installer-replaces).

There is no flag that frees a uid, and there will not be one. See
[uid-policy.md](uid-policy.md).

## `fleetix doctor`

Not a generic health check. Every item is either a property the design claims or
something that has already happened here once.

| check | why |
|---|---|
| duplicate runners | a `wildpc disable` is undone by the next `apply`; two runners then polled one inbox and a 404 body counted as one item of work |
| shared dir | `/srv/fleet` is `root:fleet 0755` — a principal that can write it can change what another principal runs |
| accounts / unregistered accounts / uid bindings | the registry and `passwd` disagree, or a uid in range belongs to nobody |
| next_uid | a uid is about to be reused |
| isolation | each principal is re-tested against `/home/payne`, the secrets store and `/data` |
| modes | home `0700`, credential `0600`, `~/agent` `0700`, all owned by the principal |
| own config | `~/.config` is writable by its principal — a runtime that cannot create its own state dies at `mkdir`, days after provisioning |
| credentials | the registry and the env file name the same things |
| unit shape | the unit still does what fleetix promises: restarts, stops on 78, comes up at boot, records why it stopped. `fleetix rewrite-unit` repairs it |
| agent | unarmed, failed, or restarting more than it runs |

Doctor reports; it never repairs. Repair is a decision.

## Settings

`~/.config/fleetix/config.toml` overrides `/etc/fleetix/config.toml`, and
`FLEETIX_*` in the environment overrides both.

```toml
registry_path  = "/var/lib/fleetix/principals.yaml"
shared_dir     = "/srv/fleet"
state_dir      = "/var/lib/fleetix/state"
group          = "fleet"
uid_range      = [40000, 40999]
restart_sec    = 10
secret_command = "wildpc secret get {name}"
```

## Operating without sudo

Creating a uid is a capability, not a file permission, so no group can express
it. And a principal's unit sets `NoNewPrivileges`, so sudo, setuid and file
capabilities cannot take effect from one — an agent that manages the fleet
cannot *become* privileged, only ask something that already is.

`fleetixd` is that something. It is socket-activated, so it is root only for the
length of one request, and systemd owns the socket's group and mode so there is
no window where they are wrong:

```
/run/fleetix/fleetixd.sock   srw-rw----  root:fleet-ops
```

Membership of `fleet-ops` is the whole authority, and `gpasswd -d` takes it away.
A principal is never a member — `doctor` fails if one is, because that principal
could then reach every other home through the ACL and nothing else about the
fleet would look different.

Verbs: `provision`, `secrets`, `pause`, `resume`, `restart`, `retire`, `purge`,
`describe`, `rename`, and `doctor` — which is read-only and returns checks, so the report keeps its rule of
never naming a check it could not make. **None takes a command and none knows
what a harness is.** Furnishing an agent — prompt,
skills, tools, installing its runtime — is file work an operator does directly
through the home ACL, and anything that must run *as* the principal goes in
`~/agent`, which its unit already runs as it. Keeping that out is what stops this
growing an opinion every time a new assistant appears.

Secrets cross as **names**, never values; the daemon resolves them itself. So a
caller can furnish a fully-credentialed principal while holding no credential —
"may create agents" and "may read secrets" are different authorities.

`SO_PEERCRED` says which uid asked, attested by the kernel, and every request is
logged with it.

**The daemon runs from its installed copy, not from a checkout.** After changing
`fleetixd`, reinstall it — and `--no-cache`, or uv reuses the build it already
has for an unchanged version number and the edit silently does not land:

```bash
sudo "$(command -v uv)" tool install --force --no-cache --from /data/repos/fleetix fleetix   # sudo's PATH has no uv
sudo install -o root -g root -m 0755 /root/.local/bin/fleetixd /usr/local/bin/fleetixd
``` The CLI routes through the socket whenever it is not already
root, so `fleetix restart planner` is the same command either way.

`retire` retires the *principal*. Its docket credential, any wild-life token and
any shared secret it held are still live; those are revoked where they were
issued.

## Declaring an agent

What an agent *is* — its loop, its prompt, its skills, its settings — is files,
and files are ordinary work for anyone in `fleet-ops`. `fleetix apply` converges
a home to what is declared for it:

```
/srv/fleet/declared/<name>/
  principal.toml    description, principal_id, secrets (names), restart_sec
  home/             copied into /home/<name>/
```

```bash
fleetix apply <name> --plan     # what would change
fleetix apply <name>            # write it, and restart so it takes
```

It is deliberately **not** a daemon verb. Converging a home needs no privilege,
and the moment it lived in `fleetixd` that daemon would have to know a pi agent
wants a `models.json` and a Claude one wants a `CLAUDE.md` — harness knowledge,
in root, changing every time an assistant does.

Nothing is ever deleted: a declaration says what an agent should have, not
everything it may have, and the agent writes its own state into the same home.
`.config/fleet`, `.docket` and `workspaces` are never converged — the first two
hold credentials that are fleetixd's and the agent's, and declaring them would be
a way to put a value in git.

Keep the directory in git — `/srv/fleet/declared` is a repo. Then what an agent
is has a history, and rolling a change back is applying an older commit. It is
owned `root:fleet-ops` and shared, so git needs
`git config --system --add safe.directory /srv/fleet/declared` once, or every
operator but its owner is refused.

Nothing in it is ever a secret: a declaration names `AGENT_X_KEY` and `fleetixd`
resolves it, so no value is written there.

A **rename** is not a new principal. Same identity, same uid, same row — only
the label changes, so `journalctl _UID=` stays continuous and still means the
same actor. Retiring and re-provisioning would split one actor across two
numbers, which is the mis-attribution `docs/uid-policy.md` exists to prevent.
Names are not reused either, retired or not, for the same reason.

The agent is stopped for it: `usermod` refuses while anything runs as that user,
and a home cannot be moved out from under a running process. What the rename does
*not* touch is the declaration, or anything else naming the old home path.

`state_dir/<name>/last-exit` is written by the principal's unit (`ExecStopPost`)
each time it stops: systemd's result, the exit code and status, whether the stub
was still in place, and when. It is world-readable because the operator reading
it without `sudo` is the point, and nothing in it is secret. The principal can
edit its unit, so the record is its account of a stop, not evidence — liveness is
always read from the kernel, and the record only explains a stop.

Every one of these may also be given as `FLEETIX_<NAME>` in the environment,
which is why **`fleetix` must never be the target of a `sudo` rule**:
`secret_command` is a setting, so `FLEETIX_SECRET_COMMAND=… sudo fleetix …` runs
whatever it names as root. `FLEETIX_MACHINE_CONFIG` and `XDG_CONFIG_HOME` reach
the same place by pointing the config elsewhere. A grant that looks like "may
provision principals" is a grant of root unless the environment is sealed, and
sealing an environment is harder than not needing to. Privileged operations go
through `fleetixd`, which takes data rather than a command and runs with a fixed
environment.

There is deliberately no url, no port and no runtime in that list. Fleetix does
not know what an agent talks to or what it is written in, and a setting is a way
of knowing.

`secret_command` is the one worth explaining. The shell provisioner called
`wildpc secret get` directly, and Wild PC's own rule is that a program must not
depend on Wild PC. Anything that prints a secret on stdout works; the default is
just what this box happens to run.
