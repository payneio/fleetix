"""The join: what the registry says and what the machine says.

`principals.yaml`, `passwd`, the kernel, and each principal's own systemd user
manager. Nothing joins them for you; this module does it once so every command
reads the same picture.

Three rules it keeps:

* **The machine wins over the registry.** The registry records what was intended;
  `passwd` and systemd record what is. Where they disagree, `doctor` says so
  rather than either file being believed.
* **What runs is read from the machine, not from the registry's prose** — from the
  running process when there is one, from `~/agent` when there is not. A
  principal owns that file and whoever armed it wrote it. The whole contract is
  that the choice lives there, so showing anything else would be showing a wish.
* **Not being able to look is not an answer.** Whether an agent runs is read from
  the kernel, which needs no privilege. The detail behind it — restarts, whether
  the unit is enabled — needs `sudo`, and without it those fields are None, not
  zero, and nothing is reported as stopped because it could not be inspected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fleetix import sysops
from fleetix.config import Config
from fleetix.provision import EXIT_RECORD, UNIT, is_unarmed
from fleetix.registry import Principal, Registry

_EXEC = re.compile(r"^\s*exec\s+(\S+)", re.MULTILINE)

#: argv[0] values that name an interpreter rather than a program. A script
#: started by its shebang runs as `[interpreter, script, ...]`.
_INTERPRETERS = {"sh", "bash", "dash", "zsh", "env", "python", "python3", "node",
                 "perl", "ruby"}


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
    #: None when it could not be read: only the principal's own manager knows.
    restarts: int | None = None
    linger: bool = False
    #: Whether anything is in the unit's cgroup. From the kernel; None only when
    #: there is no cgroup v2 to ask.
    running: bool | None = None
    #: What the unit's ExecStopPost wrote the last time it stopped.
    last_exit: dict[str, str] | None = None
    #: Whether the principal's own manager and home were read, which needs sudo.
    inspected: bool = False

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
        if self.unit_state is not None:
            if self.unit_state == "failed" or self.last_result not in (None, "success"):
                return "failed"
            if self.unit_state == "active":
                return "ok"
            return "stopped"
        # The principal's manager was not asked. The kernel says whether anything
        # runs, and the unit's own record of its last stop says why it stopped.
        if self.running:
            return "ok"
        if self.last_exit and self.last_exit.get("result") not in (None, "", "success"):
            return "failed"
        if self.running is None:
            return "unknown"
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


def program_of(argv: list[str], agent_path: str) -> str:
    """What a running agent is, named the way `read_agent` names it.

    `~/agent` that execs a program becomes that program, so it is named. One that
    stays running itself — a loop around a runner — is `custom`, as it is when
    read from the file.
    """
    head = argv[0]
    if Path(head).name in _INTERPRETERS and len(argv) > 1:
        head = next((arg for arg in argv[1:] if not arg.startswith("-")), head)
    if head == agent_path:
        return "custom"
    return Path(head).name


def status_of(person: Principal, config: Config, deep: bool = True) -> Status:
    """Everything knowable about one principal.

    The kernel's view is always read: it needs no privilege. `deep` adds what
    needs `sudo`, and is skipped when `sudo` cannot be used from here at all.
    """
    status = Status(principal=person, account=sysops.name_of(person.uid))
    if status.account is None:
        return status

    status.linger = sysops.linger_enabled(status.account)
    pids = sysops.unit_pids(person.uid, UNIT)
    status.running = None if pids is None else bool(pids)
    if pids:
        pid = sysops.main_pid(pids)
        argv = sysops.process_argv(pid) if pid else None
        started = sysops.process_started(pid) if pid else None
        if argv:
            status.agent_program = program_of(argv, f"/home/{status.account}/agent")
        if started:
            status.since = datetime.fromtimestamp(started, tz=timezone.utc)
    status.last_exit = sysops.read_exit_record(config.state_dir / status.account / EXIT_RECORD)
    if status.last_exit and not status.running:
        status.unarmed = status.last_exit.get("unarmed") == "1"

    if not deep or sysops.sudo_unavailable():
        return status

    unit = sysops.systemd_show(
        status.account, UNIT, "ActiveState", "UnitFileState", "Result",
        "NRestarts", "ActiveEnterTimestamp",
    )
    if not unit:
        return status   # sudo works but this did not; say nothing rather than guess
    status.inspected = True
    status.unit_state = unit.get("ActiveState")
    status.unit_enabled = unit.get("UnitFileState")
    status.last_result = unit.get("Result") or None
    status.restarts = int(unit.get("NRestarts") or 0)
    status.since = _timestamp(unit.get("ActiveEnterTimestamp")) or status.since
    program, status.unarmed = read_agent(status.account)
    if not status.running or status.agent_program is None:
        status.agent_program = program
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
