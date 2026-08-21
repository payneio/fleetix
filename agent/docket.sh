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

#: Ask somebody something. `dk_ask <subject> <delegate> <terms> [label]`
#
# An agent that needs a decision opens an entry with itself as requester and the
# person who asked it as delegate. That is the same loop in the other direction:
# asking a question is offering an intention to answer one, and a question you
# have not answered is something you owe. It replaces a separate Request table
# that could say who was asked but not whether they ever agreed to answer.
#
# Prints the new entry's id, so the caller can say which work is waiting on it.
dk_ask() {
  dk -X POST http://d/entries \
    -d "$(jq -n --arg s "$1" --arg d "$2" --arg t "$3" --arg l "${4:-}" \
          '{subject:$s, delegate:$d, terms:$t} + (if $l=="" then {} else {subject_label:$l} end)')" \
    | jq -r '.id // empty'
}

#: Say which entry this one is waiting on. `dk_blocked <entry-id> <on-entry-id> [note]`
#
# Before this the connection was a sentence in an update note, so a reader could
# not tell work that is stuck behind a question from work nobody is doing. The
# register clears it on its own when the question is answered -- `is_blocked` is
# derived from whether that entry is still open, so there is nothing to remember.
dk_blocked() {
  dk -o /dev/null -w '%{http_code}' -X POST "http://d/entries/$1/moves" \
     -d "$(jq -n --arg b "$2" --arg n "${3:-}" \
           '{move:"update", blocked_on:$b, note:($n|select(.!=""))}')"
}

#: Of my open entries, the ones it is my turn to act on.
#
# After reporting a blocker the ball is in the other party's court, and acting
# again before they answer is not diligence -- it is a loop. This was learned the
# expensive way twice: first an agent re-claimed a queued task every minute, then
# it re-ran an accepted one every minute and posted an update each time, six
# model calls in six minutes to say the same thing.
#
# The rule used to be reimplemented here, in one client. It is the register's now
# -- `whose_turn` folds it over the move log, so a client that has never heard of
# it still cannot be told it is holding something it is not. All that is left
# here is comparing that answer to who we are.
dk_my_turn() {  # <entries-json> <me> <state>
  printf '%s' "$1" | jq -c --arg st "$3" \
    '[.[] | select(.state==$st and .whose_turn=="delegate" and .your_role=="delegate")]'
}
