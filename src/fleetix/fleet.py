"""The join: what the registry says, what the machine says, what docket says.

Answering "what is my fleet doing" means four sources that nothing joins for you
— `principals.yaml`, `passwd`, each principal's own systemd user manager, and the
register. This module does the join once so every command reads the same picture.

Two rules it keeps:

* **The machine wins over the registry.** The registry records what was intended;
  `passwd` and systemd record what is. Where they disagree, `doctor` says so
  rather than either file being believed.
* **What runs is read from `~/agent`, not from the registry's prose.** A principal
  owns that file and may have changed it. The whole contract is that the choice
  lives there, so showing anything else would be showing a wish.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fleetix import sysops
from fleetix.config import Config
from fleetix.docket import Docket
from fleetix.registry import Principal, Registry

SERVICE = "fleet-agent.service"
TIMER = "fleet-agent.timer"

_EXEC = re.compile(r"^\s*exec\s+(\S+)", re.MULTILINE)
_EXPORT = re.compile(r"^\s*export\s+([A-Z_]+)=(\S+)", re.MULTILINE)


@dataclass
class Status:
    """One principal, as far as anything on this box can say."""

    principal: Principal
    account: str | None = None
    agent_program: str | None = None
    agent_env: dict[str, str] | None = None
    timer_state: str | None = None
    timer_enabled: str | None = None
    service_state: str | None = None
    last_result: str | None = None
    last_run: datetime | None = None
    linger: bool = False
    party: str | None = None
    offered: int = 0
    accepted: int = 0
    docket_ok: bool = False

    @property
    def name(self) -> str:
        return self.principal.name

    @property
    def uid(self) -> int:
        return self.principal.uid

    @property
    def running(self) -> bool:
        return self.timer_state == "active"

    @property
    def health(self) -> str:
        """One word for the table. Retired outranks everything: it is not a fault."""
        if not self.principal.active:
            return "retired"
        if self.account is None:
            return "missing"
        # Both are read: while a unit is activating systemd resets `Result` to
        # success, so a check that runs during a tick would call a unit that has
        # failed every time healthy. `ActiveState` keeps saying `failed`.
        if self.service_state == "failed" or self.last_result not in (None, "success"):
            return "failed"
        if not self.running:
            return "paused"
        return "ok"


def _timestamp(raw: str | None) -> datetime | None:
    if not raw or not raw.startswith("@"):
        return None
    seconds = int(raw[1:])
    if seconds == 0:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def since(moment: datetime | None) -> str:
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


def read_agent(name: str) -> tuple[str | None, dict[str, str]]:
    """What a principal's `~/agent` actually runs, and what it sets first.

    Needs `sudo`: the home is 0700 and that is the design, not an obstacle.
    """
    text = sysops.read_privileged(Path(f"/home/{name}/agent"))
    if text is None:
        return None, {}
    match = _EXEC.search(text)
    program = match.group(1).rsplit("/", 1)[-1] if match else None
    return program, dict(_EXPORT.findall(text))


def status_of(
    person: Principal,
    config: Config,
    register: Docket | None = None,
    identities: list[dict] | None = None,
    deep: bool = True,
) -> Status:
    """Everything knowable about one principal. `deep=False` skips sudo and HTTP."""
    status = Status(principal=person, account=sysops.name_of(person.uid))
    if status.account is None or not deep:
        return status

    status.linger = sysops.linger_enabled(status.account)
    timer = sysops.systemd_show(
        status.account, TIMER, "ActiveState", "UnitFileState"
    )
    status.timer_state = timer.get("ActiveState")
    status.timer_enabled = timer.get("UnitFileState")
    service = sysops.systemd_show(
        status.account, SERVICE, "ActiveState", "Result", "ExecMainStartTimestamp"
    )
    status.service_state = service.get("ActiveState")
    status.last_result = service.get("Result") or None
    status.last_run = _timestamp(service.get("ExecMainStartTimestamp"))
    if status.last_run is None:
        # systemd forgets a unit nothing references any more — pause it and its
        # last start goes with it. journald is the record that survives.
        seconds = sysops.last_journal_time(person.uid)
        if seconds is not None:
            status.last_run = datetime.fromtimestamp(seconds, tz=timezone.utc)
    status.agent_program, status.agent_env = read_agent(status.account)

    if register is not None:
        for row in identities or []:
            if row.get("uid") == person.uid and not row.get("revoked_at"):
                status.party = row.get("party")
        if status.party:
            entries = register.entries(status.party)
            status.docket_ok = entries is not None
            status.offered, status.accepted = Docket.counts(entries, status.party)
    return status


def gather(
    config: Config,
    registry: Registry,
    register: Docket | None = None,
    include_retired: bool = False,
    deep: bool = True,
) -> list[Status]:
    identities = register.identities() if (register and deep) else None
    return [
        status_of(person, config, register, identities, deep=deep)
        for person in registry.principals(include_retired=include_retired)
    ]
