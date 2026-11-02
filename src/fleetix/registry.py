"""The registry — every principal ever allocated, including retired ones.

`docs/uid-policy.md` states the rule: take `next_uid`, increment it, never
decrement it, and on retirement set `valid_to` and keep the row forever. That
rule used to live in a comment asking whoever ran the provisioner to bump a
number in the same commit. Here it is the only way to get a uid: `allocate()`
checks the registry *and* `passwd`, appends the row and bumps `next_uid` in one
write. Nothing in this module can clear a uid or lower `next_uid`.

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
# Every principal ever allocated, including retired ones. Rows are never deleted
# and `uid` is never cleared or reused — see docs/uid-policy.md.
#
# principal_id is the identity (a Wild Life Person id). uid is one *binding* of
# that identity, valid on this machine for [valid_from, valid_to).
#
# Written by `fleetix provision` and `fleetix retire`. Editing it by hand is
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
            )
            if include_retired or person.active:
                out.append(person)
        return out

    def get(self, name: str) -> Principal | None:
        for person in self.principals():
            if person.name == name:
                return person
        return None

    def _row(self, name: str):
        for row in self.rows:
            if row.get("name") == name:
                return row
        return None

    def allocated_uids(self) -> set[int]:
        return {int(row["uid"]) for row in self.rows if row.get("uid") is not None}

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
        uid_min: int = 40000,
        uid_max: int = 40999,
        when: date | None = None,
    ) -> int:
        """Take the next uid and record the principal. One write, or none.

        Refuses a uid that any row ever held, and one that `passwd` already knows
        — the second check matters because an account can outlive the row that
        described it, and re-adopting its number is exactly what the policy
        forbids.
        """
        if self.get(name) is not None:
            raise PolicyError(f"{name} is already in the registry")
        uid = self.next_uid
        if not uid_min <= uid <= uid_max:
            raise PolicyError(
                f"next_uid {uid} is outside the fleetix range {uid_min}–{uid_max} "
                "(docs/uid-policy.md)"
            )
        if uid in self.allocated_uids():
            raise PolicyError(f"uid {uid} is already recorded — uids are never reused")
        existing = sysops.name_of(uid)
        if existing is not None:
            raise PolicyError(
                f"uid {uid} already exists on this machine as {existing!r}. "
                "uids are never reused; raise next_uid past it."
            )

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
        self.rows.append(row)
        self.data["next_uid"] = uid + 1  # never decremented
        self.save()
        return uid

    def retire(self, name: str, when: date | None = None) -> Principal:
        """Set `valid_to` and keep everything else. The uid stays, forever."""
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
        # and two rows answering to one name makes that unreadable — so names are
        # not reused any more than uids are.
        if self._row(new) is not None:
            raise PolicyError(
                f"{new} is already in the registry — a name is not reused, "
                "retired or not"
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
            if key in {"uid", "name"}:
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
