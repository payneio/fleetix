"""What an agent *is*, as files, and converging a home to match.

Deliberately not in `fleetixd`. Converging a home is ordinary file work — the
operator group reaches every home by ACL — and the moment this lived in the
privileged daemon it would need to know that a pi agent wants a `models.json`
and a Claude one wants a `CLAUDE.md`. That is harness knowledge, it changes every
time an assistant does, and root is the worst possible place to keep it.

So: the daemon does what only root can (the account, the credential file, the
unit), and this does the rest as whoever is running it.

```
<declared>/<name>/
  principal.toml    description, principal_id, secrets (names), restart_sec
  home/             copied into /home/<name>/, set-gid makes it the principal's
```

Keep `<declared>` in git. Then "what is this agent" is a file you can read
without sudo, "what changed and when" is the log, and rolling back is applying an
older commit — none of which is true of a 0700 home.
"""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from fleetix import sysops
from fleetix.config import Config

#: `~/agent` is exec'd by the unit as the principal. Everything else only has to
#: be readable by it. Both rely on the home's set-gid bit putting the file in the
#: principal's own group, which is what makes an operator's writes usable without
#: a chown — the one thing no group membership can grant.
AGENT_MODE = 0o770
FILE_MODE = 0o660
#: Any other file declared executable keeps that: a harness or a tool put on
#: `~/.local/bin` is no use to the principal written 0660.
EXEC_MODE = AGENT_MODE
DIR_MODE = 0o770

#: Never converged, whatever a declaration says. The first two are fleetix's and
#: hold resolved secrets; the third the agent buys for itself from a ticket.
RESERVED = (".config/fleet", ".docket", "workspaces")


@dataclass
class Spec:
    name: str
    description: str | None = None
    principal_id: str | None = None
    secrets: list[str] = field(default_factory=list)
    restart_sec: int | None = None
    root: Path = Path(".")

    @property
    def home(self) -> Path:
        return self.root / "home"


@dataclass
class Change:
    path: str
    op: str          # create | replace

    def __str__(self) -> str:
        return f"   {self.op:>6}  {self.path}"


def declared_dir(config: Config) -> Path:
    return config.declared_dir


def load(config: Config, name: str) -> Spec:
    root = declared_dir(config) / name
    manifest = root / "principal.toml"
    if not manifest.is_file():
        raise FileNotFoundError(f"no declaration at {manifest}")
    data = tomllib.loads(manifest.read_text())
    return Spec(
        name=name,
        description=data.get("description"),
        principal_id=data.get("principal_id"),
        secrets=list(data.get("secrets") or []),
        restart_sec=data.get("restart_sec"),
        root=root,
    )


def _reserved(relative: Path) -> bool:
    return any(str(relative) == r or str(relative).startswith(r + "/") for r in RESERVED)


def _executable(spec: Spec, relative: Path) -> bool:
    return str(relative) == "agent" or bool((spec.home / relative).stat().st_mode & 0o111)


def mode_for(spec: Spec, relative: Path) -> int:
    if str(relative) == "agent":
        return AGENT_MODE
    return EXEC_MODE if _executable(spec, relative) else FILE_MODE


def diff(spec: Spec, home: Path) -> list[Change]:
    """What converging would do. Files only — nothing is ever deleted.

    A declaration says what an agent *should* have, not everything it may have:
    the agent writes its own state into the same home, and an apply that removed
    whatever it did not mention would eat that. Removing something is therefore
    an explicit act, not a side effect of tidying a file.
    """
    changes: list[Change] = []
    for relative in declared_files(spec):
        target = home / relative
        existing = sysops.read_privileged(target, max_bytes=1 << 20)
        if existing is None:
            changes.append(Change(str(relative), "create"))
        elif existing != (spec.home / relative).read_text():
            changes.append(Change(str(relative), "replace"))
        elif _executable(spec, relative) and not _is_executable(target):
            # Same bytes, but the principal cannot run them.
            changes.append(Change(str(relative), "replace"))
    return changes


def _is_executable(target: Path) -> bool:
    stat = sysops.stat_privileged(target)
    return stat is not None and bool(int(stat[0], 8) & 0o111)


def declared_files(spec: Spec) -> list[Path]:
    """Every file a declaration puts into a home, relative to it, reserved paths
    excluded — what an apply writes, and so what an operator owns in there."""
    source = spec.home
    if not source.is_dir():
        return []
    return [path.relative_to(source) for path in sorted(source.rglob("*"))
            if not path.is_dir() and not _reserved(path.relative_to(source))]


def converge(spec: Spec, home: Path, changes: list[Change]) -> None:
    """Write the declared files into the home, as whoever is running this.

    Ownership lands on the operator and the group on the principal, via set-gid.
    That is enough: the principal can read what it needs and execute `~/agent`,
    and nothing had to chown, which needs root.
    """
    for change in changes:
        source = spec.home / change.path
        target = home / change.path
        target.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
        # Write beside it and rename over, rather than opening the target: the
        # file already there is the principal's, often 0700, and an operator can
        # write the *directory* without being able to write that file. Rename is
        # also atomic, so an agent reading its own loop never sees half of one.
        scratch = target.with_name(f".{target.name}.fleetix")
        shutil.copyfile(source, scratch)
        scratch.chmod(mode_for(spec, Path(change.path)))
        scratch.replace(target)


def secrets_differ(spec: Spec, recorded: tuple[str, ...]) -> bool:
    """Whether the declaration asks for credentials the principal does not hold.

    The registry records credential *names*, which is the same shape a
    declaration uses, so this compares like with like — and never sees a value.
    Without it, repointing an agent at a new key would change the declaration and
    nothing else, which is the kind of silent half-change this design exists to
    avoid.
    """
    return set(spec.secrets) != set(recorded)


def plan_text(spec: Spec, changes: list[Change], provisioning: bool,
              resecret: bool = False) -> str:
    lines = []
    if resecret and not provisioning:
        lines.append(f"   grant   {', '.join(spec.secrets) or 'nothing'}  "
                     "(names; fleetixd resolves)")
    if provisioning:
        lines.append(f"   create  the principal {spec.name}"
                     + (f" — {spec.description}" if spec.description else ""))
        if spec.secrets:
            lines.append(f"   grant   {', '.join(spec.secrets)}  (names; fleetixd resolves)")
    lines += [str(change) for change in changes]
    if changes or resecret:
        lines.append("  restart  fleet-agent")
    return "\n".join(lines) or "   nothing to do — the home already matches"
