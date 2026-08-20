# Docket helpers, sourced by an agent.
#
# An agent reads its own inbox and answers it. Note what is *not* here: no token
# is presented anywhere. The socket is the credential -- the kernel tells docket
# which uid connected and docket looks up which party that is. An agent cannot
# claim to be another agent, and losing a token is not a way in.
#
# Everything is over $DOCKET_SOCK. If it is unreachable the agent does nothing
# and says so; it must never fall back to guessing what it was asked to do.

: "${DOCKET_SOCK:=/run/docket/docket.sock}"

dk() { curl -s --unix-socket "$DOCKET_SOCK" -H 'Content-Type: application/json' "$@"; }

dk_me() { dk http://d/me | jq -r '.party // empty'; }

#: Entries where I am a party and the conversation is still open.
dk_open() { dk "http://d/entries?party=$(printf %s "$1" | jq -sRr @uri)&open_only=true"; }

#: One move. `dk_move <entry-id> <move> [note]`
dk_move() {
  dk -o /dev/null -w '%{http_code}' -X POST "http://d/entries/$1/moves" \
     -d "$(jq -n --arg m "$2" --arg n "${3:-}" '{move:$m, note:($n|select(.!=""))}')"
}

#: The wild-life task id behind an entry's subject, or empty if it is not one.
dk_task_id() { printf '%s' "$1" | sed -n 's/^wild-life:task:\(.*\)$/\1/p'; }
