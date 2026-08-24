# Setting up a new agent

**Fleetix decides nothing about what an agent runs.** `~/agent` does, and that
file belongs to the principal. This is what a home has to give a program before
any of them will start — which is a different question from what to run, and the
only half of it fleetix can answer.

What to run, and how to invoke each assistant headlessly, is
[docket's harness](../../docket/harness/README.md): one runner, one wrapper per
assistant. Read [contract.md](contract.md) first; everything here is downstream
of it.

## Where an agent lives

```
/home/<principal>/agent    0700, owned by the principal — the whole interface
```

Fleetix writes it once at provision time, as a stub carrying `# fleetix:unarmed`
on line two, and never writes it again. An installer replaces it with its own
`sudo install -o <principal> -g fleet -m 0700`, then restarts the unit. There is
no shared copy, no search path and no `fleetix arm` — the details are in
[contract.md](contract.md#the-stub-and-what-an-installer-replaces).

**It is expected to keep running.** The unit restarts it when it exits; exit
`78` to say don't. Cadence is its business: a program that loops, one that holds
a connection, and one that exits after each tick and lets the restart be the
schedule are all equally at home.

## The shape

```bash
#!/usr/bin/env bash
# What this agent is, in one line.
set -uo pipefail

export PATH="$HOME/.local/bin:$PATH"       # its own runtime, in its own home
export HARNESS_WRAPPER="$HOME/harness/wrappers/pi"

# Credentials arrive from ~/.config/fleet/env via the unit; nothing else is set
# for you. Everything this program needs to know, it says here.
while :; do
  "$HOME/harness/runner" || echo "runner exited $?" >&2
  sleep 60
done
```

Three things worth noticing. The loop is here, not in a timer — fleetix schedules
nothing. The runtime is on `$PATH` from the principal's own home. And nothing in
this file came from the unit, which supplies the credential file and nothing else.

## What the home has to give the runtime

A fresh principal's home has a stub, a credential file and a unit. Every runtime
wants more than that, and all of it has to be *its own*.

**Its own `~/.config`.** Runtimes keep state there — `~/.config/opencode`,
`~/.claude`, `~/.pi`, `~/.openclaw`, `~/.amplifier`. If the principal cannot write
to `~/.config`, its runtime dies at `mkdir` the first time it is given work and
not one moment earlier. That happened here: `researcher` ran green for four days
because it was idle, and

```
EACCES: permission denied, mkdir '/home/researcher/.config/opencode'
```

was waiting behind the first offer it accepted. `fleetix doctor` now checks it.

**Its own credentials, never the operator's.** They go in
`~/.config/fleet/env`, `0600`, written at provision time from `--secret
NAME=SECRET`. A personal credential is not transferable: payne's `claude` runs on a
Max subscription, so `planner` holds an `ANTHROPIC_API_KEY` of its own — billed
and revocable separately. The registry records credential *names*; `fleetix
doctor` compares them with what the env file actually holds, because those drift.

**Becoming the principal.** `sudo -u <name> -i` gives you a login shell in its
home. Nothing else will: the accounts carry `!` in `shadow`, so no password
authenticates them, and there is no `~/.ssh` — sudo on this box is the only way
in, which is the property worth keeping.

One thing that shell does not inherit is `XDG_RUNTIME_DIR`, so `systemctl --user`
meets `Failed to connect to bus: No medium found` and the agent cannot manage its
own unit. One line fixes it, and it is worth putting in the principal's
`.bash_profile` if you will be in there often:

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
```

**A browser, if it needs one.** A principal has no login session and no seat:
`DISPLAY` and `WAYLAND_DISPLAY` are unset, so headless works and `headless:
false` does not without `xvfb-run`. Everything else a browser needs is there —
Chrome renders a real page over the network as uid 40001 with nobody logged in,
which is the question worth having actually asked.

Two things to know before it works:

- **The browsers must be reachable.** `~/.cache/ms-playwright` in the operator's
  `0700` home is not. Either install per principal, point
  `PLAYWRIGHT_BROWSERS_PATH` at one copy under `/srv/fleet` — a case where
  sharing is exactly what that directory is for — or use `channel: "chrome"` and
  drive the system browser, which is world-readable.
- **The sandbox is a machine-wide question, not a fleetix one.** Ubuntu 24.04
  sets `kernel.apparmor_restrict_unprivileged_userns=1`, so an unprivileged user
  namespace is refused for *every* account here, the operator's included.
  Chromium falls back to its setuid helper and works; if that ever stops, the fix
  is an AppArmor profile, not something in the home.

**Its own runtime.** Fleetix installs none, and a principal cannot reach the
operator's: `/home/payne` is `0700` and `/data` is denied, which `doctor`
re-tests. So `sudo -u <principal> -i` and install it the way its own instructions
say.

Sharing one is possible — `/srv/fleet` is readable by every principal, which is
the only reason it exists — but it works for one kind of program and not the
other:

| kind | e.g. | sharing a copy |
|---|---|---|
| self-contained binary | `claude` (314M), `opencode` (176M) | works: install a copy into `/srv/fleet`. A *symlink* would not — it cannot resolve through a `0700` parent |
| interpreted | `pi`, `openclaw`, `amplifier-agent` | does not work: the launcher is not the program |

`pi` is a node program, so a copy of the launcher resolves nothing without node
and its `node_modules`. The `openclaw` launcher on this box execs
`/data/repos/openclaw/openclaw.mjs`. Amplifier Agent says it outright: *"Install
as the same user that will run the host process. Installing as a different user …
leaves the binary undiscoverable at spawn time."*

Nothing checks any of this, and nothing puts anything in `/srv/fleet` for you.

## The five runtimes

Where each assistant's headless invocation lives, and what it needs from the home:

| runtime | wrapper | what it wants in the home |
|---|---|---|
| Claude Code | `docket/harness/wrappers/claude` | `ANTHROPIC_API_KEY` of its own; state in `~/.claude` |
| opencode | `docket/harness/wrappers/opencode` | a provider key **and** its own `~/.config/opencode/opencode.jsonc` declaring the provider — the key alone will not resolve a model id |
| pi | `docket/harness/wrappers/pi` | node of its own; `npm i -g @earendil-works/pi-coding-agent` |
| Amplifier Agent | `docket/harness/wrappers/amplifier` | `uv`, `curl` and `git` at run time; installed **as the principal** |
| OpenClaw | *none yet* | see below |

The invocations themselves belong with the wrappers, in
[docket/harness/README.md](../../docket/harness/README.md) — one place, next to
the code that runs them.

**OpenClaw has no wrapper**, so what is known about it is written down here until
it does. `openclaw agent --local --json --message "$PROMPT"` runs one turn with
the embedded agent; without `--local` the CLI asks a Gateway to do it, and a
fleetix principal has no Gateway. State goes to `~/.openclaw` or
`$OPENCLAW_STATE_DIR`. It must be installed as the principal: the launcher on
this box execs a path under `/data`, which a principal cannot read.

## Putting one to work

```bash
fleetix provision analyst \
  --secret DOCKET_TICKET=AGENT_ANALYST_TICKET \
  --secret ANTHROPIC_API_KEY \
  --principal-id <person-id> --plan          # drop --plan when it reads right

sudo -u analyst -i                           # install its runtime and its agent
# ... then, as the operator:
fleetix restart analyst
fleetix logs analyst -n 40                   # what journald saw
fleetix doctor                               # isolation, modes, its own config, credentials
```

Between the first command and the second, `fleetix ls` says `unarmed`. That is
not a failure and it is not a wait — it is a principal with everything except a
program, which is exactly what fleetix produces.

The first run of a new agent usually fails, and the useful question is *where*.
`ls` says whether it is up and how many times it has restarted; `logs` says what
it said. An agent that exits 0 and does nothing is the failure worth catching,
and the reason it is caught here at all is that `journalctl _UID=` was written by
journald rather than by the agent.
