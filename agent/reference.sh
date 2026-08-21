#!/usr/bin/env bash
# An agent that answers its own docket inbox.
#
# It is offered work, and it accepts or declines. It does the work it accepted
# and delivers it. It never reaches into a queue and takes something nobody
# offered it -- which is what the previous version did, and on 2026-08-20 that
# meant an agent began a brief it had never agreed to while the register still
# read `offered`.
#
# Identity is a credential this agent holds: the token at $DK_CRED
# carries this process's uid and docket resolves it. See fleetix/docs/contract.md.
#
# `set -e` is intentionally NOT used (lots of conditionals).
set -uo pipefail

export PATH="/srv/fleet/bin:$HOME/.local/bin:$PATH"
NAME="${1:?usage: reference.sh <agent-name>}"
DIR="${AGENT_DIR:?AGENT_DIR not set}"
API="${WILD_LIFE_API_URL:-http://localhost:9005}"
TOKEN="${WILD_LIFE_WORKER_TOKEN:?worker token missing}"
: "${AGENT_RUNTIME:=claude}"
: "${AGENT_MODEL:=sonnet}"
: "${AGENT_MAX_ACCEPT:=3}"
# shellcheck source=agent/docket.sh
. "$(dirname "${BASH_SOURCE[0]}")/docket.sh"

mkdir -p "$DIR/logs"
ts() { date -Is; }
wl() { curl -s -H "Authorization: Bearer $TOKEN" "$@"; }

exec 9>"$DIR/.lock"
if ! flock -n 9; then echo "$(ts) $NAME busy, skip"; exit 0; fi

dk_enrol || exit 1
ME="$(dk_me)"
if [ -z "$ME" ]; then
  echo "$(ts) $NAME cannot reach docket at $DOCKET_URL — doing nothing" >&2
  exit 1
fi

open="$(dk_open "$ME")"
[ -z "$open" ] && open='[]'
offered="$(printf '%s' "$open" | jq -c '[.[] | select(.state=="offered" and .your_role=="delegate")]')"
accepted="$(dk_my_turn "$open" "$ME" accepted)"
n_off="$(printf '%s' "$offered" | jq 'length')"
n_acc="$(printf '%s' "$accepted" | jq 'length')"

# Answer what has been asked. Accepting is a promise, so it is a move this agent
# makes for itself -- nobody records it on its behalf.
taken=0
while read -r eid; do
  [ -z "$eid" ] && continue
  [ "$taken" -ge "$AGENT_MAX_ACCEPT" ] && break
  code="$(dk_move "$eid" accept "picked up by $NAME")"
  if [ "$code" = "200" ]; then taken=$((taken+1)); echo "$(ts) $NAME accepted $eid"; fi
done < <(printf '%s' "$offered" | jq -r '.[].id')

work="$(printf '%s' "$open" | jq -c "[.[] | select(.your_role==\"delegate\")]")"
[ "$taken" = 0 ] && [ "$n_acc" = 0 ] && { echo "$(ts) $NAME idle ($n_off offered, 0 accepted)"; exit 0; }

# Re-read: what we just accepted is now ours to do.
accepted="$(dk_my_turn "$(dk_open "$ME")" "$ME" accepted)"
ids="$(printf '%s' "$accepted" | jq -r '[.[].subject] | map(sub("^wild-life:task:";"")) | join(",")')"
[ -z "$ids" ] && { echo "$(ts) $NAME nothing accepted to work"; exit 0; }

LOG="$DIR/logs/$(date +%Y%m%d-%H%M%S).log"
KICKOFF="You are the ${NAME} agent. You have accepted these task ids: [${ids}]. Read each with the tasks tools, do what you can now, update each task's status and notes, and raise a Request (addressed to the right person) whenever you need a decision or input — do not guess or loop. Only act within your scope, then stop."

echo "$(ts) $NAME working $(printf '%s' "$accepted" | jq 'length') accepted -> $LOG"
cd "$DIR" || exit 1
case "$AGENT_RUNTIME" in
  claude)
    MCP="$(jq -n --arg u "$API/mcp-worker" --arg a "Bearer $TOKEN" \
      '{mcpServers:{personal:{type:"http",url:$u,headers:{Authorization:$a}}}}')"
    # --allowedTools is not optional: without it the run reaches the model,
    # discovers it may not call the MCP tools, explains that politely, and exits
    # 0. Every tick then re-does it. That is what was happening before this line
    # existed, and only the log said so.
    claude -p "$KICKOFF" --model "$AGENT_MODEL" \
      --mcp-config "$MCP" --strict-mcp-config --permission-mode acceptEdits \
      --allowedTools "mcp__personal" \
      --max-turns 40 --output-format json --no-session-persistence \
      >"$LOG" 2>&1 || echo "$(ts) $NAME claude exit $?" >>"$LOG"
    ;;
  opencode)
    WILD_LIFE_WORKER_TOKEN="$TOKEN" opencode run --dir "$DIR" --agent "$NAME" \
      --model "$AGENT_MODEL" "$KICKOFF" >"$LOG" 2>&1 \
      || echo "$(ts) $NAME opencode exit $?" >>"$LOG"
    ;;
  *) echo "$(ts) $NAME unknown AGENT_RUNTIME=$AGENT_RUNTIME" >&2; exit 1 ;;
esac

# Deliver what actually closed. The *runner* reads the outcome off wild-life
# rather than believing the model: an agent that says it finished and a task
# that is still open disagree, and the task is the evidence.
while read -r row; do
  eid="$(printf '%s' "$row" | jq -r '.id')"
  tid="$(dk_task_id "$(printf '%s' "$row" | jq -r '.subject')")"
  [ -z "$tid" ] && continue
  st="$(wl "$API/tasks/$tid" | jq -r '.status // empty')"
  case "$st" in
    completed) dk_move "$eid" deliver "task marked $st" >/dev/null
               echo "$(ts) $NAME delivered $eid" ;;
    waiting)   # Blocked on a decision. Ask the party who asked us -- a question
               # is an entry in the other direction, and it stays outstanding
               # until they answer, which is the whole point of asking in the
               # register rather than in a note nobody is accountable for.
               who="$(printf '%s' "$row" | jq -r '.requester')"
               note="$(wl "$API/tasks/$tid" | jq -r '.notes // "" ' | head -c 400)"
               lbl="$(printf '%s' "$row" | jq -r '.subject_label // empty')"
               qid="$(dk_ask "wild-life:task:$tid" "$who" "${note:-Blocked; needs a decision.}" "$lbl")"
               if [ -n "$qid" ]; then
                 dk_blocked "$eid" "$qid" "blocked — asked $who" >/dev/null
               else
                 dk_move "$eid" update "blocked — asked $who, but the question did not open" >/dev/null
               fi
               echo "$(ts) $NAME $eid blocked; asked $who" ;;
    *)         # Say so *in the register*, not only in a log nobody reads. A run
               # that changes nothing and exits 0 is the S44 failure exactly, and
               # the whole point of a shared record is that it is where silence
               # becomes visible.
               # The runtime's own summary, not a slice of its JSON. A report
               # made of 200 random characters is barely better than silence,
               # which is the thing this line exists to avoid.
               why="$(jq -r '.result // .error // empty' "$LOG" 2>/dev/null | head -c 240)"
               [ -z "$why" ] && why="$(tail -c 240 "$LOG" 2>/dev/null | tr -d '\000')"
               dk_move "$eid" update "run finished without completing the task (status $st): ${why:-no output}" >/dev/null
               echo "$(ts) $NAME $eid not finished (status $st) — left accepted, reported" ;;
  esac
done < <(printf '%s' "$accepted" | jq -c '.[]')
echo "$(ts) $NAME done"
