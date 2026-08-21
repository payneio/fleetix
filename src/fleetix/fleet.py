"""The join: what the registry says and what the machine says.

`principals.yaml`, `passwd`, and each principal's own systemd user manager.
Nothing joins them for you; this module does it once so every command reads the
same picture.

Two rules it keeps:

* **The machine wins over the registry.** The registry records what was intended;
  `passwd` and systemd record what is. Where they disagree, `doctor` says so
  rather than either file being believed.
* **What runs is read from `~/agent`, not from the registry's prose.** A principal
  owns that file and whoever armed it wrote it. The whole contract is that the
  choice lives there, so showing anything else would be showing a wish.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fleetix import sysops
from fleetix.config import Config
from fleetix.provision import UNIT, is_unarmed
from fleetix.registry import Principal, Registry

_EXEC = re.compile(r"^\s*exec\s+(\S+)", re.MULTILINE)


@dataclass
class Status:
    """One principal, as far as anything on this box can say."""

    principal: Principal
    account: str | None = None
    agent_program: str | None = None
    unarmed: bool = False
    unit_state: str | None = None
    unit_enabled: str | None = None
    last_result: str | None = None
    since: datetime | None = None
    restarts: int = 0
    linger: bool = False

    @property
    def name(self) -> str:
        return self.principal.name

    @property
    def uid(self) -> int:
        return self.principal.uid

    @property
    def health(self) -> str:
        """One word for the table.

        Order matters. Retired outranks everything: it is not a fault. Unarmed
        comes next, because a stub that exits 78 puts the unit in `failed` and
        reporting that as a failure would be reporting the absence of an agent as
        a broken one.
        """
        if not self.principal.active:
            return "retired"
        if self.account is None:
            return "missing"
        if self.unarmed:
            return "unarmed"
        if self.unit_state == "failed" or self.last_result not in (None, "success"):
            return "failed"
        if self.unit_state == "active":
            return "ok"
        return "stopped"


def _timestamp(raw: str | None) -> datetime | None:
    if not raw or not raw.startswith("@"):
        return None
    seconds = int(raw[1:])
    if seconds == 0:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def uptime(moment: datetime | None) -> str:
    """How long it has been up — a duration, not a point in the past."""
    return ago(moment).removesuffix(" ago")


def ago(moment: datetime | None) -> str:
    """How long ago, in the smallest unit that still says something."""
    if moment is None:
        return "—"
    delta = (datetime.now(tz=timezone.utc) - moment).total_seconds()
    if delta < 90:
        return f"{int(delta)}s ago"
    if delta < 5400:
        return f"{int(delta // 60)}m ago"
    if delta < 172800:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def read_agent(name: str) -> tuple[str | None, bool]:
    """What a principal's `~/agent` runs, and whether anything is installed there.

    Needs `sudo`: the home is 0700 and that is the design, not an obstacle.
    """
    text = sysops.read_privileged(Path(f"/home/{name}/agent"))
    if text is None:
        return None, False
    if is_unarmed(text):
        return None, True
    match = _EXEC.search(text)
    if match:
        return match.group(1).rsplit("/", 1)[-1], False
    # Armed, but not by exec'ing one thing — a loop around a one-tick runner is
    # the shape docket's harness wants. There is no single program to name, and
    # guessing one from a shell script would be worse than saying so.
    return "custom", False


def status_of(person: Principal, config: Config, deep: bool = True) -> Status:
    """Everything knowable about one principal. `deep=False` skips sudo."""
    status = Status(principal=person, account=sysops.name_of(person.uid))
    if status.account is None or not deep:
        return status

    status.linger = sysops.linger_enabled(status.account)
    unit = sysops.systemd_show(
        status.account, UNIT, "ActiveState", "UnitFileState", "Result",
        "NRestarts", "ActiveEnterTimestamp",
    )
    status.unit_state = unit.get("ActiveState")
    status.unit_enabled = unit.get("UnitFileState")
    status.last_result = unit.get("Result") or None
    status.restarts = int(unit.get("NRestarts") or 0)
    status.since = _timestamp(unit.get("ActiveEnterTimestamp"))
    status.agent_program, status.unarmed = read_agent(status.account)
    return status


def gather(
    config: Config,
    registry: Registry,
    include_retired: bool = False,
    deep: bool = True,
) -> list[Status]:
    return [
        status_of(person, config, deep=deep)
        for person in registry.principals(include_retired=include_retired)
    ]
