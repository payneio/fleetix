# Docket helpers, sourced by an agent.
#
# An agent reads its own inbox and answers it, over HTTP, holding a credential
# that names it. This used to be a unix socket with no credential at all: the
# kernel told docket which uid had connected and that was that. Docket dropped
# peer credentials because they needed unix accounts to exist, worked on one
# machine only, and decided nothing -- no rule ever consulted the flag they set.
#
# What that costs is worth being clear about rather than discovering. The token
# in $DK_CRED is now the whole of this agent's identity: anything that can read
# that file can be this agent, from anywhere that can reach the register, until
# somebody revokes it. It is mode 600 in a mode 700 directory and it is the thing
# to protect on this box.
#
# If docket is unreachable the agent does nothing and says so; it must never fall
# back to guessing what it was asked to do.

: "${DOCKET_URL:=http://127.0.0.1:9006}"
: "${DOCKET_HOME:=$HOME/.docket}"
: "${DK_CRED:=$DOCKET_HOME/credential}"
#: Where provisioning leaves a single-use ticket. Spent on first run and deleted.
: "${DK_TICKET:=$DOCKET_HOME/ticket}"

dk() { curl -s -H "Authorization: Bearer $(cat "$DK_CRED" 2>/dev/null)" \
            -H 'Content-Type: application/json' "$@"; }

#: Trade the ticket for a credential, once, on first run.
#
# This is the only moment a long-lived secret exists anywhere but here: docket
# mints it, we write it, and the ticket -- which was short-lived and single-use --
# is deleted. Nothing has to carry a durable credential onto this machine.
dk_enrol() {
  [ -s "$DK_CRED" ] && return 0
  [ -s "$DK_TICKET" ] || { echo "$(ts) $NAME has neither a credential nor a ticket" >&2; return 1; }
  mkdir -p "$DOCKET_HOME" && chmod 700 "$DOCKET_HOME"
  out="$(curl -s -X POST "$DOCKET_URL/enrol" \
         -H "Authorization: Bearer $(cat "$DK_TICKET")" -H 'Content-Type: application/json' \
         -d "$(jq -n --arg l "$NAME on $(hostname -s)" '{label:$l}')")"
  tok="$(printf '%s' "$out" | jq -r '.token // empty')"
  [ -n "$tok" ] || { echo "$(ts) $NAME could not enrol: $out" >&2; return 1; }
  ( umask 077; printf '%s' "$tok" > "$DK_CRED" )
  rm -f "$DK_TICKET"
  echo "$(ts) $NAME enrolled as $(printf '%s' "$out" | jq -r .party)" >&2
}

dk_me() { dk "$DOCKET_URL/me" | jq -r '.party // empty'; }

#: Entries where I am a party and the conversation is still open.
dk_open() { dk "$DOCKET_URL/entries?party=$(printf %s "$1" | jq -sRr @uri)&open_only=true"; }

#: One move. `dk_move <entry-id> <move> [note]`
dk_move() {
  dk -o /dev/null -w '%{http_code}' -X POST "$DOCKET_URL/entries/$1/moves" \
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
  dk -X POST $DOCKET_URL/entries \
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
  dk -o /dev/null -w '%{http_code}' -X POST "$DOCKET_URL/entries/$1/moves" \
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
