# Setting up a new agent

**Fleetix decides nothing about what an agent runs.** `~/agent` does, and that
file belongs to the principal. This is how to write one — for Claude Code,
opencode, pi, OpenClaw and Amplifier Agent — and what each of them needs from a
home that starts out with nothing in it.

Read [contract.md](contract.md) first. Everything here is downstream of it.

## Where an agent lives

```
~/.config/fleetix/agents/<name>.sh    you write it here
/srv/fleet/<name>-agent               `fleetix sync` installs it, 0755 root:fleet
/home/<principal>/agent               execs it — written once, then it is the principal's
```

```bash
fleetix provision <principal> --agent <name> --secret <SECRET> [--extra <SECRET>...]
fleetix edit <principal>       # the third file: what this principal actually runs
fleetix sync                   # after editing the first
```

`sync` reinstalls the middle file for every agent on the search path. It does not
touch `~/agent`: fleetix writes that once, at provision time, and never again.

## One agent per runtime, not one runner with a switch

`agent/reference.sh` has an `AGENT_RUNTIME=claude|opencode` switch. That is *that
script's* business and it is not a pattern to extend. A shared runner that lists
the runtimes puts the choice back into one file every principal shares, which is
the thing `~/agent` exists to prevent.

A new runtime is a new file in `~/.config/fleetix/agents/`. Copy the shape below
and change the one line in the middle.

## The shape

```bash
#!/usr/bin/env bash
# What this agent is, in one line.
set -uo pipefail                       # not -e: this is mostly conditionals

export PATH="$HOME/.local/bin:/srv/fleet/bin:$PATH"
NAME="${1:?usage: <this> <agent-name>}"
DIR="${AGENT_DIR:?AGENT_DIR not set}"
. "$(dirname "${BASH_SOURCE[0]}")/docket.sh"

exec 9>"$DIR/.lock"                    # a run can outlast the 60s tick
flock -n 9 || { echo "$(date -Is) $NAME busy, skip"; exit 0; }

dk_enrol || exit 1                     # first run: spend the ticket, keep the token
ME="$(dk_me)"                          # identity from the credential we hold
[ -z "$ME" ] && { echo "cannot reach docket — doing nothing" >&2; exit 1; }

# Answer what was offered. Accepting is a promise, so the agent makes it itself.
while read -r eid; do
  [ -n "$eid" ] && dk_move "$eid" accept "picked up by $NAME" >/dev/null
done < <(dk_open "$ME" | jq -r '.[] | select(.state=="offered" and .your_role=="delegate") | .id')

work="$(dk_my_turn "$(dk_open "$ME")" "$ME" accepted)"
[ "$(jq length <<<"$work")" = 0 ] && { echo "$(date -Is) $NAME idle"; exit 0; }

# ── the one line that differs per runtime ────────────────────────────────
<runtime> ... >"$LOG" 2>&1

# Close the loop from evidence, not from what the model said. A run that changes
# nothing and exits 0 must still report — in the register, not only in the log.
```

Four rules the shape encodes, each of which was learned rather than designed:

| | |
|---|---|
| **Identity is a credential, and it is the thing to protect** | the token at `$DK_CRED` *is* this agent; it was the kernel's word for it until docket dropped peer credentials |
| **It is offered work; it never takes work nobody offered it** | a queue cannot express a refusal, so an agent reading one can only ever say yes |
| **It does not act while the ball is in the other party's court** | `dk_my_turn` skips anything whose last move was its own `update` |
| **The runner reads the outcome, the model does not report it** | an agent that says it finished and a task still open disagree; the task is the evidence |

Helpers in `docket.sh`: `dk_me`, `dk_open`, `dk_move`, `dk_my_turn`, `dk_task_id`,
`dk_ask`, `dk_blocked`.

## What the home has to give the runtime

A fresh principal's home has an agent, a workspace, a credential file and a unit.
Every runtime below wants more than that, and all of it has to be *its own*.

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
`~/.config/fleet/env`, `0600`, written at provision time from `--secret` and
`--extra`. A personal credential is not transferable: payne's `claude` runs on a
Max subscription, so `planner` holds an `ANTHROPIC_API_KEY` of its own — billed
and revocable separately. The registry records credential *names*; `fleetix
doctor` compares them with what the env file actually holds, because those drift.

**Its own runtime.** `/srv/fleet/bin` holds copies for convenience, and it only
works for one kind of program:

| kind | runtimes | how it gets one |
|---|---|---|
| self-contained binary | `claude`, `opencode` | copied to `/srv/fleet/bin` at provision; a symlink would not resolve through a `0700` home |
| interpreted | `pi`, `openclaw`, `amplifier-agent` | **installed by the principal, into its own home** |

The second row is not a limitation. `pi` is a node program, so a copy of the
launcher resolves nothing without node and its `node_modules`. The `openclaw`
launcher on this box execs `/data/repos/openclaw/openclaw.mjs`, and a principal
cannot read `/data` — by design, and `fleetix doctor` re-tests it. Amplifier
Agent says it outright: *"Install as the same user that will run the host
process. Installing as a different user … leaves the binary undiscoverable at
spawn time."*

So: `sudo -u <principal> -i` and install it the way its own instructions say.

## The five runtimes

### Claude Code

```bash
claude -p "$KICKOFF" --model "${AGENT_MODEL:-sonnet}" \
  --permission-mode acceptEdits \
  --max-turns 40 --output-format json --no-session-persistence \
  >"$LOG" 2>&1
```

Credential `ANTHROPIC_API_KEY`, its own. State in `~/.claude`.

With MCP, `--allowedTools` is not optional:

```bash
MCP="$(jq -n --arg u "$API/mcp-worker" --arg a "Bearer $TOKEN" \
  '{mcpServers:{personal:{type:"http",url:$u,headers:{Authorization:$a}}}}')"
claude -p "$KICKOFF" --mcp-config "$MCP" --strict-mcp-config \
  --allowedTools "mcp__personal" ...
```

Without it the run reaches the model, discovers it may not call the tools,
explains that politely, and exits **0**. Every tick then re-does it, and only the
log says so.

### opencode

```bash
opencode run --dir "$DIR" --agent "$NAME" --model "${AGENT_MODEL:-litellm/auto}" \
  --format json "$KICKOFF" >"$LOG" 2>&1
```

Credential: whatever its provider needs — here `LITELLM_MASTER_KEY` against
`localhost:4000`. State in `~/.local/share/opencode`.

**The key is not enough.** A model id like `litellm/auto` is resolved through the
principal's own `~/.config/opencode/opencode.jsonc`, which declares the provider.
The operator's copy is not visible from another uid and nothing copies it for
you. Write one as the principal:

```bash
sudo -u researcher -i
mkdir -p ~/.config/opencode && cat > ~/.config/opencode/opencode.jsonc <<'JSON'
{
  "$schema": "https://opencode.ai/config.json",
  "model": "litellm/auto",
  "provider": { "litellm": { "npm": "@ai-sdk/openai-compatible", "name": "LiteLLM",
    "options": { "baseURL": "http://localhost:4000/v1", "apiKey": "{env:LITELLM_MASTER_KEY}" },
    "models": { "auto": { "name": "auto" } } } }
}
JSON
```

### pi

```bash
pi -p --mode json --no-session \
  --provider anthropic --model "${AGENT_MODEL:-claude-sonnet-5}" \
  --tools read,bash,edit,write \
  "$KICKOFF" >"$LOG" 2>&1
```

`-p` is the non-interactive mode; `--no-session` keeps nothing between ticks,
which is what a disposable home wants. `--tools` is an allowlist — take it, the
way `--allowedTools` is taken above. The key comes from the provider's env var or
`--api-key`; `--provider` defaults to google, so set it explicitly. Model ids are
whatever `pi --list-models` reports for that provider.

Install it as the principal (`npm install -g @earendil-works/pi-coding-agent`),
which means the principal needs node of its own.

### OpenClaw

```bash
openclaw agent --local --json --message "$KICKOFF" >"$LOG" 2>&1
```

`--local` is the part that matters. Without it the CLI asks a Gateway to run the
turn, and a fleetix principal has no Gateway — the embedded path is the one that
fits a timer. Provider keys come from the environment, so the env file supplies
them like any other credential.

State goes to `~/.openclaw`, or `$OPENCLAW_STATE_DIR`; `--profile <name>` isolates
it further. Install it as the principal: the launcher on this box points into
`/data`, which the principal cannot read.

### Amplifier Agent

```bash
amplifier-agent run -y --output json --display ndjson --cwd "$DIR" \
  "$KICKOFF" >"$LOG" 2>&1
```

`-y` auto-approves tool calls and is required headless — without it the run waits
for an approval nobody is there to give. `--output json --display ndjson` is the
pair every wrapper passes: the reply envelope on stdout, notifications on stderr.

Install as the principal, and only as the principal:

```bash
sudo -u <principal> -i
uv tool install --from git+https://github.com/microsoft/amplifier-agent amplifier-agent
amplifier-agent prepare     # prime the bundle cache; first run is otherwise slow
amplifier-agent doctor      # env, providers, paths
```

It needs `uv`, `curl` and `git` at run time, not just at install time — bundles
and modules are fetched by cloning. Credential `ANTHROPIC_API_KEY` (or another
provider's) from the env file; prefer that over `amplifier-agent auth set`, which
caches a credential in the home rather than taking it from the unit.

## Putting one to work

```bash
fleetix provision analyst --agent analyst \
  --secret AGENT_ANALYST_TOKEN --extra ANTHROPIC_API_KEY \
  --party <wild-life-person-id> --plan     # drop --plan when it reads right

fleetix run analyst          # tick now, do not wait a minute
fleetix logs analyst -n 40   # what journald saw
fleetix doctor               # isolation, modes, its own config, credentials, ticks
```

The first tick of a new agent usually fails, and the useful question is *where*.
`fleetix ls` says whether it ran at all; `fleetix logs` says what it said;
`fleetix inbox` says whether the register agrees that it did anything. An agent
that exits 0, changes nothing and reports nothing is the failure worth catching,
which is why the shape above reports into the register even when the run produced
nothing.
