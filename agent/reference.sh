#!/usr/bin/env bash
# Fleet agent runner — poll a worker's queue, claim work, run the CLI headless.
#
# Invoked by a per-agent Wild PC job (~/.wildpc/deployments/jobs/agent-*.yaml), which
# supplies env: PERSONAL_API_URL, AGENT_RUNTIME (claude|opencode), AGENT_MODEL,
# AGENT_PERSON_ID, PERSONAL_API_WORKER_TOKEN. Two shapes of agent:
#   * MCP agents (planner/researcher): read their queue + act through the personal MCP.
#   * Coding agent (sets AGENT_REPO_DEFAULT): a pure coder with NO MCP — the runner
#     resolves the task's target repo (a `repo: <name>` hint against ~/agents/repos.yaml,
#     else the default), works it in an isolated git worktree off HEAD, and marks the
#     task done/blocked from the git outcome.
# `set -e` is intentionally NOT used (lots of conditionals).
set -uo pipefail

# systemd jobs get a minimal PATH; make sure both CLIs resolve. /srv/fleet/bin is
# the shared copy an agent running under its own uid uses — payne's home is 0700.
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:/srv/fleet/bin:$PATH"

NAME="${1:?usage: reference.sh <agent-name>}"
# A fleetix principal owns its home, so it sets AGENT_DIR outright. AGENTS_HOME is
# the legacy shape — one home holding many agents — kept for agents still run by
# payne. See /data/repos/fleetix/docs/contract.md.
AGENTS_HOME="${AGENTS_HOME:-/home/payne/agents}"
DIR="${AGENT_DIR:-$AGENTS_HOME/$NAME}"
# Accept both the new WILD_LIFE_* env names and the legacy PERSONAL_API_* ones
# (the job env flips to WILD_LIFE_* on `wildpc apply`; tolerate either so a cron
# fire during the cutover never breaks). Downstream refs use PERSONAL_API_URL.
: "${WILD_LIFE_API_URL:=${PERSONAL_API_URL:-http://localhost:9005}}"
PERSONAL_API_URL="$WILD_LIFE_API_URL"
: "${AGENT_RUNTIME:=claude}"
: "${AGENT_MODEL:=claude-sonnet-5}"
: "${AGENT_MAX_CLAIM:=3}"
TOKEN="${WILD_LIFE_WORKER_TOKEN:-${PERSONAL_API_WORKER_TOKEN:?worker token env (WILD_LIFE_WORKER_TOKEN or PERSONAL_API_WORKER_TOKEN) missing}}"

mkdir -p "$DIR/logs"
LOG="$DIR/logs/$(date +%Y%m%d-%H%M%S).log"
ts() { date -Is; }
api() { curl -s -H "Authorization: Bearer $TOKEN" "$@"; }

# Single-flight: skip this tick if a previous run is still going (essential at 60s).
exec 9>"$DIR/.lock"
if ! flock -n 9; then echo "$(ts) $NAME busy, skip"; exit 0; fi

# Poll the queue (cheap, read-only). Exit fast when there's nothing to do.
tasks_json="$(api "$PERSONAL_API_URL/tasks/mine")" || tasks_json='[]'
inbox_json="$(api "$PERSONAL_API_URL/requests/inbox")" || inbox_json='[]'
n_tasks="$(printf '%s' "$tasks_json" | jq 'length' 2>/dev/null || echo 0)"
n_inbox="$(printf '%s' "$inbox_json" | jq 'length' 2>/dev/null || echo 0)"
if [ "$n_tasks" -eq 0 ] && [ "$n_inbox" -eq 0 ]; then
  echo "$(ts) $NAME idle (0 tasks, 0 inbox)"
  exit 0
fi

# Claim up to AGENT_MAX_CLAIM tasks atomically; keep only the ones we actually win.
claimed=()
while read -r tid; do
  if [ -z "$tid" ]; then continue; fi
  code="$(api -o /dev/null -w '%{http_code}' -X POST "$PERSONAL_API_URL/tasks/$tid/claim")"
  if [ "$code" = "200" ]; then claimed+=("$tid"); fi
  if [ "${#claimed[@]}" -ge "$AGENT_MAX_CLAIM" ]; then break; fi
done < <(printf '%s' "$tasks_json" | jq -r '.[].id')

if [ "${#claimed[@]}" -eq 0 ] && [ "$n_inbox" -eq 0 ]; then
  echo "$(ts) $NAME nothing to claim (tasks held by others), no inbox"
  exit 0
fi

# ===========================================================================
# CODING AGENT — isolated worktree, no MCP; the runner drives the task lifecycle.
# ===========================================================================
resolve_repo() { awk -v n="$1" -F': *' '$1==n {print $2; exit}' "$AGENTS_HOME/repos.yaml" 2>/dev/null; }

if [ -n "${AGENT_REPO_DEFAULT:-}" ]; then
  TID="${claimed[0]:-}"
  if [ -z "$TID" ]; then echo "$(ts) $NAME no claimable coding task"; exit 0; fi

  bookkeep() {  # <status> <notes>
    api -o /dev/null -X PATCH "$PERSONAL_API_URL/tasks/$TID" -H 'Content-Type: application/json' \
      -d "$(jq -n --arg s "$1" --arg n "$2" '{status:$s,notes:$n}')"
  }
  raise_req() {  # <subject> <body>
    api -o /dev/null -X POST "$PERSONAL_API_URL/requests" -H 'Content-Type: application/json' \
      -d "$(jq -n --arg s "$1" --arg b "$2" --arg e "$TID" \
            '{subject:$s,body:$b,kind:"input",entity_type:"task",entity_id:$e}')"
  }

  task_json="$(api "$PERSONAL_API_URL/tasks/$TID")"
  title="$(printf '%s' "$task_json" | jq -r '.title // ""')"
  desc="$(printf '%s' "$task_json" | jq -r '.description // ""')"
  tnotes="$(printf '%s' "$task_json" | jq -r '.notes // ""')"

  # Which repo? a `repo: <name>` hint in the task, else the agent's default.
  reponame="$(printf '%s\n%s\n%s' "$title" "$desc" "$tnotes" \
    | grep -oiE 'repo:[[:space:]]*[A-Za-z0-9._/-]+' | head -1 \
    | sed -E 's/^repo:[[:space:]]*//I')"
  reponame="${reponame:-$AGENT_REPO_DEFAULT}"
  REPO="$(resolve_repo "$reponame")"

  if [ -z "$REPO" ] || [ ! -d "$REPO/.git" ]; then
    allowed="$(awk -F': *' '/^[A-Za-z0-9._-]+:/ {print $1}' "$AGENTS_HOME/repos.yaml" 2>/dev/null | paste -sd, -)"
    bookkeep waiting "Task names unknown repo '$reponame'. Allowed: ${allowed}."
    raise_req "Coder: unknown repo '$reponame'" \
      "Task '$title' targets repo '$reponame', which isn't in the fleet registry (allowed: ${allowed}). Add it to ~/agents/repos.yaml or fix the task."
    echo "$(ts) $NAME task $TID -> waiting (unknown repo '$reponame')"
    exit 0
  fi

  # Isolated worktree off the resolved repo's HEAD (never its live working tree).
  git -C "$REPO" worktree prune 2>/dev/null || true
  if [ -d "$DIR/worktrees" ]; then  # reap worktrees older than 3 days
    find "$DIR/worktrees" -mindepth 1 -maxdepth 1 -type d -mtime +3 2>/dev/null |
      while read -r old; do git -C "$REPO" worktree remove --force "$old" 2>/dev/null || true; done
  fi
  stamp="$(date +%Y%m%d-%H%M%S)"
  BRANCH="agent/$NAME/$stamp"
  WT="$DIR/worktrees/$stamp"
  mkdir -p "$DIR/worktrees"
  if ! git -C "$REPO" worktree add -q -b "$BRANCH" "$WT" HEAD 2>>"$LOG"; then
    bookkeep waiting "Could not create a worktree in ${REPO}."
    echo "$(ts) $NAME worktree add failed"
    exit 1
  fi

  CODER_PROMPT="You are a focused software engineer. Implement EXACTLY this one task in the repo checkout at ${WT} (repo: ${reponame}), then stop. Do nothing else.

TASK: ${title}
${desc}
${tnotes:+Prior notes: ${tnotes}}

Steps:
1. Read ${WT}/AGENTS.md (and any CLAUDE.md it points to) for the build/test commands, architecture and conventions.
2. Implement the task by editing files under ${WT} ONLY. This is an isolated branch checked out off committed HEAD — the live tree is elsewhere and you will NOT see anyone's uncommitted work.
3. Run the repo's tests/lint for what you changed and make them pass.
4. Commit to the current branch: (cd ${WT} && git add -A && git commit -m '<clear message>'). Do NOT push. Do NOT use the word 'claude' in the message (a hook rejects it).
If you truly cannot finish, write ${WT}/BLOCKED.md explaining exactly what you need, and do NOT commit."

  echo "$(ts) $NAME coding task $TID in '${reponame}' -> ${BRANCH} ($WT) -> $LOG"
  cd "$DIR" || exit 1
  claude -p "$CODER_PROMPT" --model "$AGENT_MODEL" --add-dir "$WT" \
    --permission-mode acceptEdits \
    --max-turns 80 --output-format json --no-session-persistence \
    >"$LOG" 2>&1 || echo "$(ts) $NAME claude exit $?" >>"$LOG"

  # The RUNNER closes the loop from the git outcome (not the LLM).
  done_commits="$(git -C "$REPO" rev-list --count "HEAD..$BRANCH" 2>/dev/null || echo 0)"
  if [ "${done_commits:-0}" -gt 0 ]; then
    bookkeep completed "Implemented on branch ${BRANCH} (${done_commits} commit(s)) in '${reponame}' — review the worktree at ${WT}."
    echo "$(ts) $NAME task $TID -> completed ($BRANCH)"
  elif [ -f "$WT/BLOCKED.md" ]; then
    blk="$(head -c 600 "$WT/BLOCKED.md")"
    bookkeep waiting "Blocked: ${blk}"
    raise_req "Coder blocked: ${title}" "${blk}"
    git -C "$REPO" worktree remove --force "$WT" 2>/dev/null || true
    git -C "$REPO" branch -D "$BRANCH" 2>/dev/null || true
    echo "$(ts) $NAME task $TID -> waiting (blocked; raised a Request)"
  elif [ -n "$(git -C "$WT" status --porcelain 2>/dev/null)" ]; then
    bookkeep waiting "Uncommitted changes left on ${BRANCH} (not committed) — review at ${WT}."
    echo "$(ts) $NAME task $TID -> waiting (uncommitted; kept worktree)"
  else
    bookkeep waiting "Coder run produced nothing — needs review."
    git -C "$REPO" worktree remove --force "$WT" 2>/dev/null || true
    git -C "$REPO" branch -D "$BRANCH" 2>/dev/null || true
    echo "$(ts) $NAME task $TID -> waiting (no output)"
  fi
  echo "$(ts) $NAME done"
  exit 0
fi

# ===========================================================================
# MCP AGENT (planner / researcher) — reads its queue + acts through the personal MCP.
# ===========================================================================
claimed_csv="$(IFS=,; echo "${claimed[*]}")"
KICKOFF="You are the ${NAME} agent. Claimed task ids: [${claimed_csv}]; ${n_inbox} open inbox request(s). Use the tasks_mine and requests_inbox tools to read your queue, do what you can now, update each task's status and notes, and raise a Request (addressed to the right person) whenever you need a decision or input — do not guess or loop. Only act within your scope, then stop."

echo "$(ts) $NAME running: ${#claimed[@]} claimed, ${n_inbox} inbox -> $LOG"
cd "$DIR" || exit 1

case "$AGENT_RUNTIME" in
  claude)
    MCP="$(jq -n --arg u "$PERSONAL_API_URL/mcp-worker" --arg a "Bearer $TOKEN" \
      '{mcpServers:{personal:{type:"http",url:$u,headers:{Authorization:$a}}}}')"
    claude -p "$KICKOFF" --model "$AGENT_MODEL" \
      --mcp-config "$MCP" --strict-mcp-config \
      --permission-mode acceptEdits \
      --max-turns 40 --output-format json --no-session-persistence \
      >"$LOG" 2>&1 || echo "$(ts) $NAME claude exit $?" >>"$LOG"
    ;;
  opencode)
    PERSONAL_API_WORKER_TOKEN="$TOKEN" opencode run --dir "$DIR" --agent "$NAME" \
      --model "$AGENT_MODEL" "$KICKOFF" >"$LOG" 2>&1 \
      || echo "$(ts) $NAME opencode exit $?" >>"$LOG"
    ;;
  *)
    echo "$(ts) $NAME unknown AGENT_RUNTIME=$AGENT_RUNTIME" >&2
    exit 1
    ;;
esac
echo "$(ts) $NAME done"
