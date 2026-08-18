#!/usr/bin/env bash
# A coding agent for a fleetix principal.
#
# Differs from agent/reference.sh in the one way that matters under a separate
# uid: it has no access to the operator's checkouts, so it CLONES what a task
# names, works, pushes a branch, and deletes the clone. There is no persistent
# repos directory and no allowlist file — what it may touch is decided by the
# scope of GITHUB_TOKEN, which the remote enforces. See docs/contract.md.
#
# Env (unit + ~/.config/fleet/env):
#   AGENT_DIR             this principal's workspace
#   WILD_LIFE_API_URL     the queue
#   WILD_LIFE_WORKER_TOKEN
#   GITHUB_TOKEN          push credential; clone works without it for public repos
#   ANTHROPIC_API_KEY     consumed by the claude CLI
#   AGENT_GIT_OWNER       default github owner (default: payneio)
#   AGENT_MODEL           default: sonnet
# `set -e` is intentionally NOT used (lots of conditionals).
set -uo pipefail

export PATH="/srv/fleet/bin:$HOME/.local/bin:$PATH"
NAME="${1:-coder}"
DIR="${AGENT_DIR:?AGENT_DIR not set}"
API="${WILD_LIFE_API_URL:-http://localhost:9005}"
TOKEN="${WILD_LIFE_WORKER_TOKEN:?worker token missing}"
OWNER="${AGENT_GIT_OWNER:-payneio}"
MODEL="${AGENT_MODEL:-sonnet}"

mkdir -p "$DIR/logs" "$DIR/scratch"
ts() { date -Is; }
api() { curl -s -H "Authorization: Bearer $TOKEN" "$@"; }

# Single-flight: a clone+build run can outlast the 60s tick.
exec 9>"$DIR/.lock"
if ! flock -n 9; then echo "$(ts) $NAME busy, skip"; exit 0; fi

tasks_json="$(api "$API/tasks/mine")" || tasks_json='[]'
n="$(printf '%s' "$tasks_json" | jq 'length' 2>/dev/null || echo 0)"
if [ "$n" -eq 0 ]; then echo "$(ts) $NAME idle (0 tasks)"; exit 0; fi

TID=""
while read -r t; do
  [ -z "$t" ] && continue
  code="$(api -o /dev/null -w '%{http_code}' -X POST "$API/tasks/$t/claim")"
  if [ "$code" = "200" ]; then TID="$t"; break; fi
done < <(printf '%s' "$tasks_json" | jq -r '.[].id')
if [ -z "$TID" ]; then echo "$(ts) $NAME nothing to claim (held by others)"; exit 0; fi

bookkeep() {  # <status> <notes>
  api -o /dev/null -X PATCH "$API/tasks/$TID" -H 'Content-Type: application/json' \
    -d "$(jq -n --arg s "$1" --arg n "$2" '{status:$s,notes:$n}')"
}
raise_req() {  # <subject> <body>
  api -o /dev/null -X POST "$API/requests" -H 'Content-Type: application/json' \
    -d "$(jq -n --arg s "$1" --arg b "$2" --arg e "$TID" \
          '{subject:$s,body:$b,kind:"input",entity_type:"task",entity_id:$e}')"
}

task_json="$(api "$API/tasks/$TID")"
title="$(printf '%s' "$task_json" | jq -r '.title // ""')"
desc="$(printf '%s' "$task_json"  | jq -r '.description // ""')"
tnotes="$(printf '%s' "$task_json" | jq -r '.notes // ""')"

# Which repo? a `repo: <name>` hint in the task, else the agent's default.
reponame="$(printf '%s\n%s\n%s' "$title" "$desc" "$tnotes" \
  | grep -oiE 'repo:[[:space:]]*[A-Za-z0-9._/-]+' | head -1 | sed -E 's/^repo:[[:space:]]*//I')"
reponame="${reponame:-${AGENT_REPO_DEFAULT:-}}"
if [ -z "$reponame" ]; then
  bookkeep waiting "Task names no repo and this agent has no default."
  raise_req "Coder: no repo named" "Task '$title' names no repo (add a 'repo: <name>' line)."
  echo "$(ts) $NAME task $TID -> waiting (no repo)"; exit 0
fi
case "$reponame" in */*) SLUG="$reponame" ;; *) SLUG="$OWNER/$reponame" ;; esac

stamp="$(date +%Y%m%d-%H%M%S)"
BRANCH="agent/$NAME/$stamp"
CLONE="$DIR/scratch/$stamp"
LOG="$DIR/logs/$stamp.log"
# Per-task and disposable: the branch lives on the remote, not here.
cleanup() { rm -rf "$CLONE"; }

# Token never enters .git/config or a remote URL.
gitc() { git -c "credential.helper=!f(){ echo username=x-access-token; echo password=\${GITHUB_TOKEN:-}; };f" "$@"; }

echo "$(ts) $NAME task $TID -> cloning $SLUG"
if ! gitc clone --depth 1 --quiet "https://github.com/$SLUG.git" "$CLONE" 2>>"$LOG"; then
  bookkeep waiting "Could not clone https://github.com/$SLUG.git — check the name or the credential's scope."
  raise_req "Coder: cannot clone '$SLUG'" "Task '$title' targets '$SLUG'. Clone failed: the repo may not exist, or GITHUB_TOKEN may not be scoped to it."
  cleanup; echo "$(ts) $NAME task $TID -> waiting (clone failed)"; exit 0
fi
git -C "$CLONE" config user.name  "${AGENT_GIT_NAME:-$NAME (fleetix)}"
git -C "$CLONE" config user.email "${AGENT_GIT_EMAIL:-$NAME@fleetix.local}"
git -C "$CLONE" checkout -q -b "$BRANCH"
BASE="$(git -C "$CLONE" rev-parse HEAD)"

PROMPT="You are a focused software engineer. Implement EXACTLY this one task in the repo checkout at ${CLONE} (repo: ${SLUG}), then stop. Do nothing else.

TASK: ${title}
${desc}
${tnotes:+Prior notes: ${tnotes}}

Steps:
1. Read ${CLONE}/AGENTS.md (and any CLAUDE.md it points to) for the build/test commands, architecture and conventions.
2. Implement the task by editing files under ${CLONE} ONLY. This is a fresh shallow clone of the default branch — you will NOT see anyone's uncommitted work.
3. Run the repo's tests/lint for what you changed and make them pass.
4. Commit to the current branch: (cd ${CLONE} && git add -A && git commit -m '<clear message>'). Do NOT push — the runner does that. Do NOT use the word 'claude' in the message (a hook rejects it).
If you truly cannot finish, write ${CLONE}/BLOCKED.md explaining exactly what you need, and do NOT commit."

echo "$(ts) $NAME coding '$title' in $SLUG -> $BRANCH -> $LOG"
cd "$DIR" || exit 1
claude -p "$PROMPT" --model "$MODEL" --add-dir "$CLONE" \
  --permission-mode acceptEdits \
  --max-turns 80 --output-format json --no-session-persistence \
  >"$LOG" 2>&1 || echo "$(ts) $NAME claude exit $?" >>"$LOG"

# The RUNNER closes the loop from the git outcome, not from what the model says.
made="$(git -C "$CLONE" rev-list --count "$BASE..HEAD" 2>/dev/null || echo 0)"
if [ "${made:-0}" -gt 0 ]; then
  if gitc -C "$CLONE" push --quiet origin "HEAD:refs/heads/$BRANCH" 2>>"$LOG"; then
    bookkeep completed "Pushed ${made} commit(s) to branch ${BRANCH} on ${SLUG}. Review with: git fetch origin ${BRANCH}"
    echo "$(ts) $NAME task $TID -> completed ($BRANCH pushed)"
  else
    bookkeep waiting "Made ${made} commit(s) but the push to ${SLUG} failed — GITHUB_TOKEN may lack write scope for this repo."
    raise_req "Coder: push rejected on '$SLUG'" "Work for '$title' is committed locally but could not be pushed. The clone is discarded; the work is lost unless the credential is fixed and the task re-run."
    echo "$(ts) $NAME task $TID -> waiting (push failed)"
  fi
elif [ -f "$CLONE/BLOCKED.md" ]; then
  blk="$(head -c 600 "$CLONE/BLOCKED.md")"
  bookkeep waiting "Blocked: ${blk}"
  raise_req "Coder blocked: ${title}" "${blk}"
  echo "$(ts) $NAME task $TID -> waiting (blocked; raised a Request)"
elif [ -n "$(git -C "$CLONE" status --porcelain 2>/dev/null)" ]; then
  bookkeep waiting "Changes were made but never committed, so nothing could be pushed — needs review."
  echo "$(ts) $NAME task $TID -> waiting (uncommitted)"
else
  bookkeep waiting "Coder run produced nothing — needs review."
  echo "$(ts) $NAME task $TID -> waiting (no output)"
fi

cleanup
echo "$(ts) $NAME done"
