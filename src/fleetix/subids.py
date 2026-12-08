"""Subordinate id blocks: the ranges in /etc/subuid and /etc/subgid that a
principal's rootless containers map into.

`useradd` hands one out by itself, from the window in /etc/login.defs. On this box
that window sat almost entirely under incus's root range, so it ran out after 13
principals and every later `useradd` failed. Fleetix now says where the block goes:
derived from the uid, so two principals can't collide, and a reused uid gets the
same block back — which is safe only because `purge` checked that nothing on the
machine still carries any id in it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fleetix.config import Config

SUBUID = Path("/etc/subuid")
SUBGID = Path("/etc/subgid")


@dataclass(frozen=True)
class Block:
    owner: str
    start: int
    count: int

    @property
    def end(self) -> int:
        """The last id in the block."""
        return self.start + self.count - 1

    def overlaps(self, other: "Block") -> bool:
        return self.start <= other.end and other.start <= self.end


def block_for(config: Config, uid: int, owner: str = "") -> Block:
    return Block(owner, config.subid_base + (uid - config.uid_min) * config.subid_count,
                 config.subid_count)


def parse(text: str) -> list[Block]:
    blocks = []
    for line in text.splitlines():
        parts = line.strip().split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            blocks.append(Block(parts[0], int(parts[1]), int(parts[2])))
    return blocks


def read(path: Path) -> list[Block]:
    try:
        return parse(path.read_text())
    except OSError:
        return []


def conflicts(block: Block, existing: list[Block]) -> list[Block]:
    """Blocks of anyone else that overlap this one."""
    return [b for b in existing if b.owner != block.owner and b.overlaps(block)]


def useradd_args(block: Block) -> list[str]:
    """Make useradd give exactly this block, for uids and gids alike."""
    args = []
    for kind in ("UID", "GID"):
        args += ["-K", f"SUB_{kind}_MIN={block.start}",
                 "-K", f"SUB_{kind}_MAX={block.end}",
                 "-K", f"SUB_{kind}_COUNT={block.count}"]
    return args


def without(text: str, owner: str) -> str:
    """The file's text with this owner's lines removed."""
    kept = [line for line in text.splitlines() if line.split(":", 1)[0] != owner]
    return "".join(f"{line}\n" for line in kept)


def renamed(text: str, old: str, new: str) -> str:
    """The file's text with this owner's lines given the new name."""
    lines = []
    for line in text.splitlines():
        owner, sep, rest = line.partition(":")
        lines.append(f"{new}{sep}{rest}" if owner == old and sep else line)
    return "".join(f"{line}\n" for line in lines)
