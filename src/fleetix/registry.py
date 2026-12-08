"""The registry — every principal ever allocated, including retired ones.

`docs/uid-policy.md` states the rule. Rows are never deleted: a row is one binding
of a uid to a principal for [valid_from, valid_to), and that is what lets a
journal line or a file be attributed. A uid is reused only after `fleetix purge`
has verified that nothing on the machine still carries it, and only once a
quarantine has passed (none for a scratch principal). `candidate()` picks the
lowest free uid, else `next_uid`; `record()` writes the row once the account
exists, so a failed `useradd` costs nothing.

The file is round-tripped rather than re-serialised, because its comments explain
the policy to whoever opens it next and a rewrite that drops them makes the file
worse than it was.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from fleetix import sysops

REGISTRY_OWNER = "root:root"
REGISTRY_MODE = "0644"

_HEADER = """\
# The fleetix principal registry.
#
# Every principal ever allocated, including retired and purged ones. Rows are never
# deleted. A uid is reused only after a verified purge and a quarantine; the rows'
# [valid_from, valid_to) intervals say who held it when — see docs/uid-policy.md.
#
# principal_id is the identity (a Wild Life Person id). uid is one *binding* of
# that identity, valid on this machine for [valid_from, valid_to).
#
# Written by `fleetix provision`, `retire` and `purge`. Editing it by hand is
# allowed; lowering next_uid is not.
"""


class PolicyError(RuntimeError):
    """A uid rule would have been broken."""


@dataclass(frozen=True)
class Principal:
    """One row, as the rest of the program wants to read it."""

    name: str
    uid: int
    principal_id: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    agent: str | None = None
    credentials: tuple[str, ...] = ()
    #: One line saying what this principal is for. `notes` is the longer story;
    #: this is what `ls` has room to print, so the roster answers "what is this?"
    #: rather than only "is it up?".
    description: str | None = None
    notes: str | None = None
    #: When `fleetix purge` verified nothing on the machine still carries this
    #: uid. Until then the uid is held, retired or not.
    purged: str | None = None
    #: A throwaway principal: retiring it purges it, and its uid is free at once.
    scratch: bool = False

    @property
    def active(self) -> bool:
        return self.valid_to is None


def _inline(values: list[str]) -> CommentedSeq:
    """A short list on one line, the way every hand-written row in this file has it."""
    sequence = CommentedSeq(values)
    sequence.fa.set_flow_style()
    return sequence


def _represent_none(representer, _data):
    """Write `valid_to: null`, not `valid_to:`.

    An empty value reads as a field somebody forgot; `null` reads as a decision.
    In this file the difference is "still valid" versus "unfinished row".
    """
    return representer.represent_scalar("tag:yaml.org,2002:null", "null")


def _yaml() -> YAML:
    parser = YAML()
    parser.preserve_quotes = True
    parser.indent(mapping=2, sequence=4, offset=2)
    parser.width = 88
    parser.representer.add_representer(type(None), _represent_none)
    return parser


class Registry:
    """The registry file, loaded, queried and written back."""

    def __init__(self, path: Path, data: CommentedMap):
        self.path = path
        self.data = data

    # ------------------------------------------------------------ loading

    @classmethod
    def load(cls, path: Path) -> "Registry":
        if not path.exists():
            raise FileNotFoundError(
                f"no registry at {path} — run `fleetix init` to create one"
            )
        data = _yaml().load(path.read_text()) or CommentedMap()
        data.setdefault("principals", [])
        return cls(path, data)

    @classmethod
    def blank(cls, path: Path, group: str = "fleet", first_uid: int = 40001) -> "Registry":
        data = _yaml().load(_HEADER + f"\nnext_uid: {first_uid}\ngroup: {group} # gid 40000\n\nprincipals: []\n")
        return cls(path, data)

    # ------------------------------------------------------------ reading

    @property
    def next_uid(self) -> int:
        return int(self.data["next_uid"])

    @property
    def rows(self) -> list:
        return self.data["principals"]

    def principals(self, include_retired: bool = True) -> list[Principal]:
        out = []
        for row in self.rows:
            person = Principal(
                name=str(row.get("name")),
                uid=int(row.get("uid")),
                principal_id=row.get("principal_id"),
                valid_from=str(row.get("valid_from")) if row.get("valid_from") else None,
                valid_to=str(row.get("valid_to")) if row.get("valid_to") else None,
                agent=row.get("agent"),
                credentials=tuple(row.get("credentials") or ()),
                description=row.get("description"),
                notes=row.get("notes"),
                purged=str(row.get("purged")) if row.get("purged") else None,
                scratch=bool(row.get("scratch")),
            )
            if include_retired or person.active:
                out.append(person)
        return out

    def get(self, name: str) -> Principal | None:
        """The principal by this name: the one not yet purged, else the latest.

        A purged name may be given again, so a name can have several rows; only
        one of them is ever unpurged.
        """
        found = [p for p in self.principals() if p.name == name]
        live = [p for p in found if not p.purged]
        return (live or found or [None])[-1]

    def _row(self, name: str):
        rows = [row for row in self.rows if row.get("name") == name]
        live = [row for row in rows if not row.get("purged")]
        return (live or rows or [None])[-1]

    def holders(self, uid: int) -> list[Principal]:
        """Every principal that has held this uid, oldest first."""
        return [p for p in self.principals() if p.uid == uid]

    def holder_at(self, uid: int, when: date) -> Principal | None:
        """Who held this uid on a given day: how a journal line is attributed."""
        day = when.isoformat()
        for person in reversed(self.holders(uid)):
            if (person.valid_from or "") <= day and (
                person.valid_to is None or day <= person.valid_to
            ):
                return person
        return None

    def allocated_uids(self) -> set[int]:
        return {int(row["uid"]) for row in self.rows if row.get("uid") is not None}

    def held_uids(self) -> set[int]:
        """Uids some unpurged row still holds: never a candidate."""
        return {int(row["uid"]) for row in self.rows
                if row.get("uid") is not None and not row.get("purged")}

    def free_uids(self, quarantine_days: int = 30, today: date | None = None) -> list[int]:
        """Uids below next_uid that every holder has been purged from, past quarantine.

        A scratch holder needs no quarantine; anyone else's uid waits, so a
        reader of fresh history is not handed a number that just changed hands.
        """
        today = today or date.today()
        held = self.held_uids()
        free = []
        for uid in sorted(self.allocated_uids() - held):
            last = self.holders(uid)[-1]
            purged = date.fromisoformat(str(last.purged)[:10])
            if last.scratch or (today - purged).days >= quarantine_days:
                free.append(uid)
        return free

    def candidate(
        self,
        *,
        uid_min: int = 40000,
        uid_max: int = 40999,
        quarantine_days: int = 30,
        today: date | None = None,
    ) -> int:
        """The uid the next principal would get: the lowest free one, else next_uid.

        Checked against `passwd` too: an account can outlive the row that
        described it, and adopting its number is the failure the policy exists
        to prevent.
        """
        for uid in [*self.free_uids(quarantine_days, today), self.next_uid]:
            if not uid_min <= uid <= uid_max:
                continue
            if uid in self.held_uids():
                if uid == self.next_uid:
                    raise PolicyError(
                        f"uid {uid} is held by an unpurged row and is not handed out "
                        "again until it is purged; next_uid was edited backwards?"
                    )
                continue
            existing = sysops.name_of(uid)
            if existing is not None:
                if uid == self.next_uid:
                    raise PolicyError(
                        f"uid {uid} already exists on this machine as {existing!r}; "
                        "raise next_uid past it"
                    )
                continue
            return uid
        raise PolicyError(
            f"no free uid: next_uid {self.next_uid} is outside the fleetix range "
            f"{uid_min}–{uid_max} and nothing purged is past quarantine "
            "(docs/uid-policy.md)"
        )

    # ------------------------------------------------------------ writing

    def allocate(
        self,
        name: str,
        *,
        principal_id: str | None = None,
        agent: str | None = None,
        credentials: list[str] | None = None,
        description: str | None = None,
        notes: str | None = None,
        scratch: bool = False,
        uid_min: int = 40000,
        uid_max: int = 40999,
        quarantine_days: int = 30,
        when: date | None = None,
    ) -> int:
        """Take a uid and record the principal in one step (no account involved)."""
        uid = self.candidate(uid_min=uid_min, uid_max=uid_max,
                             quarantine_days=quarantine_days, today=when)
        self.record(name, uid, principal_id=principal_id, agent=agent,
                    credentials=credentials, description=description, notes=notes,
                    scratch=scratch, when=when)
        return uid

    def record(
        self,
        name: str,
        uid: int,
        *,
        principal_id: str | None = None,
        agent: str | None = None,
        credentials: list[str] | None = None,
        description: str | None = None,
        notes: str | None = None,
        scratch: bool = False,
        when: date | None = None,
    ) -> None:
        """Write the row for a uid that `candidate()` gave. One write.

        Called once the account exists, so a provision that fails before then
        leaves no row and spends no uid.
        """
        existing = self.get(name)
        if existing is not None and not existing.purged:
            raise PolicyError(f"{name} is already in the registry")
        if uid in self.held_uids():
            raise PolicyError(f"uid {uid} is held by an unpurged row")

        row = CommentedMap()
        row["name"] = name
        row["principal_id"] = principal_id
        row["uid"] = uid
        # A `date`, not its string: the rows written by hand before this module
        # existed are unquoted YAML dates, and a file people read should not
        # advertise which rows a program wrote.
        row["valid_from"] = when or date.today()
        row["valid_to"] = None
        row["agent"] = agent or "unarmed"
        if description:
            row["description"] = description
        row["credentials"] = _inline(credentials or [])
        if notes:
            row["notes"] = notes
        if scratch:
            row["scratch"] = True
        self.rows.append(row)
        if uid >= self.next_uid:
            self.data["next_uid"] = uid + 1  # never decremented
        self.save()

    def retire(self, name: str, when: date | None = None) -> Principal:
        """Set `valid_to` and keep everything else. The uid stays held until a purge."""
        row = self._row(name)
        if row is None:
            raise PolicyError(f"{name} is not in the registry")
        if row.get("valid_to"):
            raise PolicyError(f"{name} was already retired on {row['valid_to']}")
        row["valid_to"] = when or date.today()
        self.save()
        person = self.get(name)
        assert person is not None
        return person

    def purge(self, name: str, when: date | None = None) -> Principal:
        """Record that nothing on the machine carries this principal's uid any more.

        Only `provision.purge` calls this, after checking. The row stays: it is
        how the uid's history is read.
        """
        row = self._row(name)
        if row is None:
            raise PolicyError(f"{name} is not in the registry")
        if not row.get("valid_to"):
            raise PolicyError(f"{name} is not retired; retire it before purging")
        if row.get("purged"):
            raise PolicyError(f"{name} was already purged on {row['purged']}")
        row["purged"] = when or date.today()
        self.save()
        purged = [p for p in self.principals() if p.name == name and p.purged]
        return purged[-1]

    def rename(self, name: str, new: str) -> Principal:
        """Change a principal's label. The uid does not move.

        A rename is not a new principal: same identity, same uid, same row. That
        is the whole point — `journalctl _UID=` stays continuous and still means
        the same actor, where retiring and re-provisioning would split one actor
        across two numbers and break exactly the provenance the uid policy
        exists to protect. Homes are disposable; the identifier is not.
        """
        row = self._row(name)
        if row is None:
            raise PolicyError(f"{name} is not in the registry")
        # Retired rows count. A retired name still owns its uid in the journal,
        # and two live rows answering to one name makes that unreadable — so a
        # name is free again only once its principal has been purged.
        taken = self.get(new)
        if taken is not None and not taken.purged:
            raise PolicyError(
                f"{new} is already in the registry — a name is reused only after "
                "its principal is purged"
            )
        row["name"] = new
        self.save()
        person = self.get(new)
        assert person is not None
        return person

    def update(self, name: str, **values) -> None:
        """Amend a row's descriptive fields. `uid` is not one of them."""
        row = self._row(name)
        if row is None:
            raise PolicyError(f"{name} is not in the registry")
        for key, value in values.items():
            if key in {"uid", "name", "purged"}:
                raise PolicyError(f"{key} is not amendable")
            row[key] = value
        self.save()

    def dumps(self) -> str:
        stream = io.StringIO()
        _yaml().dump(self.data, stream)
        return stream.getvalue()

    def save(self) -> None:
        sysops.write_maybe_privileged(
            self.path, self.dumps(), REGISTRY_OWNER, REGISTRY_MODE
        )
