# The CLI

**Fleetix gives an agent somewhere to run and an identity to run as. The CLI is
how the operator arranges that and how they see what came of it.**

Four things on this box know something about a principal and none of them knows
enough alone: the registry says what was intended, `passwd` says what exists,
each principal's own systemd user manager says whether it is ticking, and
[docket](../../docket/docs/protocol.md) says what it has been offered. Every
command below reads the same join.

## Setup

```bash
uv sync
uv run fleetix init          # creates /var/lib/fleetix and ~/.config/fleetix
uv run fleetix ls
```

`init` adopts an existing `principals.yaml` if it finds one in the working
directory, and copies any agent programs that are not the shipped ones into
`~/.config/fleetix/agents/`. It is idempotent and never overwrites a registry.

## Looking

| command | what |
|---|---|
| `fleetix ls [--watch] [--all]` | one row per principal: agent, state, last run, inbox. `--all` includes retired rows |
| `fleetix show <name>` | the row, the credential *names*, what `~/agent` runs, the unit, the inbox, the last ten journal lines |
| `fleetix logs <name> [-f] [-n N]` | `journalctl _UID=<uid>` — provenance the agent did not write |
| `fleetix inbox [name]` | open entries where this principal is the delegate |
| `fleetix doctor` | see below |

The journal needs only the `adm` group. Anything that looks *inside* a home needs
`sudo`, because the home is `0700` and the operator not being able to read it by
accident is the property the design is built on.

`ls` reads what each `~/agent` actually execs. The registry's `agent` field is
prose written when the principal was provisioned; the file is the principal's own
and it may have changed it. Showing the prose would be showing a wish.

The inbox columns keep `offered` and `accepted` apart. One is work that has not
been answered; the other is a promise the agent has made. Collapsing them into a
count would hide the distinction the protocol exists for.

## Changing

| command | what |
|---|---|
| `fleetix provision <name> --secret <SECRET> [--extra <SECRET>...] [--agent <name>] [--party <person-id>] [--plan]` | a uid, a home, a credential, a user manager, and the registry row |
| `fleetix retire <name> [--purge-home]` | stops it and sets `valid_to`. The uid stays |
| `fleetix run <name>` | tick now instead of waiting for the timer |
| `fleetix pause` / `resume <name>` | its timer off and on; account and credential untouched |
| `fleetix edit <name>` | `$EDITOR` on its `~/agent`, as that principal |
| `fleetix sync` | reinstall the shared parts to `/srv/fleet` |

`--agent` names a program in `~/.config/fleetix/agents/` or one shipped with
fleetix. Writing one — and what each runtime needs from a home that starts empty
— is [agents.md](agents.md).

`provision` checks everything it can before it takes a uid — the name is free,
the agent resolves, every named secret reads back non-empty — because a uid spent
on a run that failed at step three is spent forever. `--plan` prints the steps
and changes nothing.

It also waits for the principal's user manager before arming the timer, and then
checks that the timer actually armed. `loginctl enable-linger` returns before
`/run/user/<uid>` exists, and `systemctl --user enable` reports a missing bus and
carries on — so without both steps a principal ends up provisioned, lingering,
credentialed and never once ticking. That is what happened the first time this
was run, and `fleetix ls` is what said so.

`--party` is the Wild Life Person id the principal acts as. Without it, docket has
no ticket to write and the principal has no way to reach docket at all
like anything off-box. That is allowed, and `--force` says so out loud.

There is no flag that frees a uid, and there will not be one. See
[uid-policy.md](uid-policy.md).

## `fleetix doctor`

Not a generic health check. Every item is either a property the design claims or
something that has already happened here once.

| check | why |
|---|---|
| duplicate runners | a `wildpc disable` is undone by the next `apply`; two runners then polled one inbox and a 404 body counted as one item of work |
| shared runner | a runner that lists runtimes puts the choice back in one file every principal shares — what `contract.md` exists to forbid |
| shared parts | `/srv/fleet` drifted from source; `fleetix sync` fixes it |
| accounts / unregistered accounts / uid bindings | the registry and `passwd` disagree, or a uid in range belongs to nobody |
| next_uid | a uid is about to be reused |
| docket credentials | a principal has no live credential, or holds one for a party the registry does not agree with |
| isolation | each principal is re-tested against `/home/payne`, the secrets store and `/data` |
| modes | home `0700`, credential `0600`, `~/agent` `0700`, all owned by the principal |
| ticks | an agent that stopped working and told only `journalctl` |

Doctor reports; it never repairs. Repair is `fleetix sync`, or a decision.

## Settings

`~/.config/fleetix/config.toml` overrides `/etc/fleetix/config.toml`, and
`FLEETIX_*` in the environment overrides both.

```toml
registry_path     = "/var/lib/fleetix/principals.yaml"
shared_dir        = "/srv/fleet"
group             = "fleet"
uid_range         = [40000, 40999]
docket_url        = "http://127.0.0.1:9006"
docket_url        = "http://127.0.0.1:9006"
wild_life_api_url = "http://localhost:9005"
secret_command    = "wildpc secret get {name}"
git_owner         = "payneio"
```

`secret_command` is the one worth explaining. The shell provisioner called
`wildpc secret get` directly, and Wild PC's own rule is that a program must not
depend on Wild PC. Anything that prints a secret on stdout works; the default is
just what this box happens to run.
