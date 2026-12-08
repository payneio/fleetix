"""Shelling out to the parts of Unix that hold a fleet.

Everything privileged goes through `sudo` here, one call at a time, so that what
fleetix needs root for is legible in one file. Reads are unprivileged wherever the
kernel allows it: `journalctl _UID=` needs only the `adm` group, and `getent` needs
nothing.

Looking *inside* another principal does need `sudo`, and that is not a wart — a
`0700` home the operator cannot read without asking is the property the whole
design is built on. Whether it is running does not: the kernel publishes every
cgroup and process to every uid, so liveness is read from there, and `sudo` only
adds detail. A shell that cannot use `sudo` at all — an agent's sandbox, with
`no_new_privs` set — then sees less, rather than something false.
"""

from __future__ import annotations

import functools
import grp
import os
import pwd
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


class Denied(RuntimeError):
    """A privileged step could not be taken."""


@dataclass(frozen=True)
class Result:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0


def run(*args: str, input_: str | None = None, check: bool = False) -> Result:
    proc = subprocess.run(
        args, capture_output=True, text=True, input=input_
    )
    result = Result(proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    if check and not result.ok:
        raise Denied(f"{' '.join(args)} failed ({result.code}): {result.err or result.out}")
    return result


@functools.cache
def sudo_unavailable() -> str | None:
    """Why `sudo` cannot be used from this process, or None when it can.

    Asked once, so a fleet of N principals is not N silent failures. That was the
    bug: every inspection failed, each failure read as "nothing there", and
    `fleetix ls` reported live agents as stopped to anyone without `sudo`.
    """
    if _no_new_privs():
        return "no_new_privs is set"
    if not shutil.which("sudo"):
        return "not installed"
    if not run("sudo", "-n", "true").ok:
        return "it wants a password; run `sudo -v` first"
    return None


def _no_new_privs() -> bool:
    try:
        status = Path("/proc/self/status").read_text()
    except OSError:
        return False
    return any(line.split()[1:] == ["1"] for line in status.splitlines()
               if line.startswith("NoNewPrivs:"))


def sudo(*args: str, input_: str | None = None, check: bool = True) -> Result:
    return run("sudo", *args, input_=input_, check=check)


def as_user(name: str, *args: str, check: bool = False) -> Result:
    """Run a command as a principal, with the runtime dir its user manager needs."""
    uid = uid_of(name)
    return sudo(
        "-u", name, f"XDG_RUNTIME_DIR=/run/user/{uid}", *args, check=check
    )


# ---------------------------------------------------------------- accounts


def uid_of(name: str) -> int | None:
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


def name_of(uid: int) -> str | None:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


def accounts_in_range(low: int, high: int) -> dict[int, str]:
    """Every account whose uid falls in the fleetix range, from `passwd`."""
    return {
        entry.pw_uid: entry.pw_name
        for entry in pwd.getpwall()
        if low <= entry.pw_uid <= high
    }


def group_exists(group: str) -> bool:
    return run("getent", "group", group).ok


def process_groups(pid: int) -> set[int] | None:
    """The supplementary gids a running process actually carries.

    Not the same question as `group_members`: membership is set when a process
    starts, so a principal added to a group afterwards keeps the old set until
    something restarts it — and for a user unit, "something" means its *user
    manager*, not the unit.
    """
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("Groups:"):
                return {int(g) for g in line.split(":", 1)[1].split()}
    except (OSError, ValueError):
        return None
    return None


def groups_named(prefix: str) -> list[str]:
    """Every group whose name starts with this prefix."""
    return sorted(g.gr_name for g in grp.getgrall() if g.gr_name.startswith(prefix))


def gid_of(group: str) -> int | None:
    result = run("getent", "group", group)
    if not result.ok or result.out.count(":") < 2:
        return None
    try:
        return int(result.out.split(":")[2])
    except (IndexError, ValueError):
        return None


def group_members(group: str) -> list[str]:
    """Members of a group, from its passwd entry. Does not include anyone whose
    *primary* group it is — which is correct here: the operator group is never a
    primary group, and a principal's own group is never an operator's."""
    result = run("getent", "group", group)
    if not result.ok or ":" not in result.out:
        return []
    members = result.out.strip().split(":")[-1]
    return [m for m in members.split(",") if m]


def ensure_group(group: str) -> None:
    """Create a group if it is missing. Idempotent; the gid is the system's to pick."""
    if not group_exists(group):
        sudo("groupadd", group, check=False)


def add_to_group(name: str, group: str) -> None:
    sudo("usermod", "-a", "-G", group, name, check=False)


def grant_acl(path: Path, group: str, perms: str = "rwx") -> None:
    """Let `group` reach inside a directory it does not own, now and in future.

    Two entries: the access ACL so the directory itself is traversable, and the
    default ACL so directories created under it inherit the grant. Files are not
    covered by the default in any useful way — the mask is taken from the mode the
    creating process asked for, so anything written 0600 stays private whatever we
    put here. That is deliberate: credentials keep their own modes and the ACL
    never overrides them.
    """
    sudo("setfacl", "-m", f"g:{group}:{perms}", str(path), check=False)
    sudo("setfacl", "-d", "-m", f"g:{group}:{perms}", str(path), check=False)


def acl_groups(path: Path) -> dict[str, str]:
    """Named-group entries on a path, as *effective* permissions.

    The entry alone does not say what a group can do: the ACL mask caps every
    named entry, and a directory created with an explicit mode takes its mask
    from that mode's group bits. So `~/.docket`, made 0700 inside a home whose
    default ACL grants the operator group rwx, carries the entry and grants
    nothing. Reporting the entry would call that a leak; reporting the
    intersection says what is true.
    """
    result = run("getfacl", "-c", str(path))
    named: dict[str, str] = {}
    mask: str | None = None
    for line in result.out.splitlines():
        line = line.split("\t")[0].strip()
        if line.startswith("mask::"):
            mask = line.split(":", 2)[2]
        elif line.startswith("group:") and line.count(":") >= 2:
            _, group, perms = line.split(":", 2)
            if group:
                named[group] = perms
    if mask is None:
        return named
    return {
        group: effective
        for group, perms in named.items()
        if (effective := "".join(c for c in perms if c in mask))
    }


# ---------------------------------------------------------------- files


def write_privileged(path: Path, content: str, owner: str, mode: str) -> None:
    """Write a file we may not own, atomically, without exposing it in transit.

    The temp file is created 0600 in our own space and installed with its final
    owner and mode in one step, so a credential file is never briefly readable.
    """
    with tempfile.NamedTemporaryFile("w", delete=False) as handle:
        handle.write(content)
        staged = Path(handle.name)
    os.chmod(staged, 0o600)
    try:
        sudo("install", "-o", owner.split(":")[0], "-g", owner.split(":")[-1],
             "-m", mode, str(staged), str(path))
    finally:
        staged.unlink(missing_ok=True)


def write_maybe_privileged(path: Path, content: str, owner: str, mode: str) -> None:
    """Write directly when we already own the file; escalate only when we must."""
    if os.access(path, os.W_OK) or (
        not path.exists() and os.access(path.parent, os.W_OK)
    ):
        staged = path.with_suffix(path.suffix + ".new")
        staged.write_text(content)
        os.chmod(staged, int(mode, 8))
        staged.replace(path)
        return
    write_privileged(path, content, owner, mode)


def read_privileged(path: Path, max_bytes: int = 4096) -> str | None:
    """Read a file inside a 0700 home. Returns None when even sudo will not."""
    if os.access(path, os.R_OK):
        return path.read_text()[:max_bytes]
    # Not `sudo()`: its output is stripped, and a file read without its trailing
    # newline never equals its declaration -- every apply then "replaced" it.
    proc = subprocess.run(["sudo", "cat", str(path)], capture_output=True, text=True)
    return proc.stdout[:max_bytes] if proc.returncode == 0 else None


def stat_privileged(path: Path) -> tuple[str, str, str] | None:
    """(mode, owner, group) of a path we may not be able to reach. None if absent."""
    result = sudo("stat", "-c", "%a %U %G", str(path), check=False)
    if not result.ok:
        return None
    mode, owner, group = result.out.split()
    return mode, owner, group


def credential_names(name: str) -> list[str]:
    """The names in a principal's env file. Never the values.

    `cut` runs under sudo rather than reading the file here, so no credential
    value is ever loaded into this process — the operator wants to know *which*
    credentials a principal holds, and that is a different question from what
    they are.
    """
    result = sudo("cut", "-d=", "-f1", f"/home/{name}/.config/fleet/env", check=False)
    if not result.ok:
        return []
    return [line.strip() for line in result.out.splitlines() if line.strip()]


#: The shell's own `test`, not /usr/bin/test. On this box that is uutils
#: coreutils, whose -r/-w read the mode bits against the owner and the primary
#: group only — no supplementary groups, no ACLs. A principal reaches what an
#: operator writes *only* through its supplementary own group, so every such file
#: read as unreadable; worse, the isolation check, which asks the same question
#: hoping for "no", could be told "no" when the answer was yes. The builtin asks
#: the kernel (faccessat), which knows.
_ACCESS = 'test -{0} "$1"'


def _access(name: str, flag: str, path: str) -> bool:
    return sudo("-u", name, "/bin/sh", "-c", _ACCESS.format(flag), "sh", path,
                check=False).ok


def is_writable_by(name: str, path: str) -> bool:
    return _access(name, "w", path)


def is_readable_by(name: str, path: str) -> bool:
    """Whether a principal can read a path. The isolation check, run any day."""
    return _access(name, "r", path)


# ---------------------------------------------------------------- systemd


def systemd_show(name: str, unit: str, *properties: str) -> dict[str, str]:
    """Properties of a unit in a principal's own user manager."""
    # `--timestamp=unix` so a *Timestamp property comes back as @epoch rather
    # than "Fri 2026-08-21 11:51:05 PDT", which is not a thing to parse.
    result = as_user(name, "systemctl", "--user", "--timestamp=unix", "show", unit,
                     *[f"--property={p}" for p in properties])
    if not result.ok:
        return {}
    values: dict[str, str] = {}
    for line in result.out.splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


# ---------------------------------------------------------------- the kernel's view
#
# None of this needs privilege. cgroupfs and /proc are readable by every uid
# (unless /proc is mounted hidepid, in which case the argv reads come back None
# and the cgroup still answers whether anything runs).


def unit_cgroup(uid: int, unit: str) -> Path:
    """Where a user unit's processes live. A unit with no `Slice=` is in app.slice."""
    return Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"
                f"/app.slice/{unit}")


def unit_pids(uid: int, unit: str) -> list[int] | None:
    """Every process in a principal's unit; empty when it is not running.

    None means the question could not be asked — no cgroup v2 here — which is
    different from an empty answer. systemd removes a unit's cgroup when the unit
    stops and the user manager's when the manager does, so an absent directory
    under a working hierarchy really is "nothing runs".
    """
    if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        return None
    try:
        text = (unit_cgroup(uid, unit) / "cgroup.procs").read_text()
    except FileNotFoundError:
        return []
    except OSError:
        return None
    return [int(pid) for pid in text.split()]


def _stat_fields(pid: int) -> list[str] | None:
    """/proc/<pid>/stat from field 3 on. The name in field 2 may hold spaces."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return text[text.rindex(")") + 2:].split()


def main_pid(pids: list[int]) -> int | None:
    """The process the unit started: the one whose parent is outside the unit."""
    members = set(pids)
    for pid in sorted(pids):
        fields = _stat_fields(pid)
        if fields is not None and int(fields[1]) not in members:
            return pid
    return None


def process_started(pid: int) -> float | None:
    """When a process started, as epoch seconds."""
    fields = _stat_fields(pid)
    if fields is None:
        return None
    try:
        boot = next(int(line.split()[1]) for line in
                    Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
    except (OSError, StopIteration):
        return None
    return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")


def process_argv(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return [part.decode(errors="replace") for part in raw.split(b"\0") if part] or None


def read_exit_record(path: Path) -> dict[str, str] | None:
    """The `key=value` file a unit's ExecStopPost leaves. World-readable by design."""
    try:
        text = path.read_text()
    except OSError:
        return None
    return dict(line.partition("=")[::2] for line in text.splitlines() if "=" in line)


def await_user_manager(name: str, timeout: float = 15.0) -> bool:
    """Wait for a principal's own `systemctl --user` to come up.

    `loginctl enable-linger` returns before the manager exists: it asks logind to
    start `user@<uid>.service` and that happens on its own schedule. Anything
    running `systemctl --user` in the meantime fails to connect to a bus that is
    not there yet, and — this is the part worth remembering — `systemctl enable`
    reports that failure and carries on, so the principal ends up provisioned,
    lingering, and never once ticking.
    """
    uid = uid_of(name)
    if uid is None:
        return False
    deadline = time.monotonic() + timeout
    runtime_dir = Path(f"/run/user/{uid}")
    while time.monotonic() < deadline:
        # Only the directory entry is checked, never its contents: it is 0700 and
        # the principal's, and the operator reading inside it would be the thing
        # this design is against. Readiness is asked of the manager itself.
        if runtime_dir.is_dir() and as_user(
            name, "systemctl", "--user", "is-system-running"
        ).out not in ("", "offline"):
            return True
        time.sleep(0.25)
    return False


def await_no_processes(name: str, timeout: float = 15.0) -> bool:
    """Wait until nothing is running as this principal.

    `userdel` refuses while a process is alive, and `loginctl terminate-user`
    returns before the kill has landed. Under the old oneshot units there was
    rarely anything running to begin with; an agent that is *meant* to keep
    running makes this the normal case rather than the rare one.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not run("pgrep", "-u", name).ok:   # exit 1 == no matching processes
            return True
        time.sleep(0.25)
    return False


def linger_enabled(name: str) -> bool:
    return Path(f"/var/lib/systemd/linger/{name}").exists()


def last_journal_time(uid: int, since: str | None = None) -> float | None:
    """When this uid last said anything, from journald.

    A more durable "last run" than systemd's own record: unit state lives in the
    manager's memory, and a `disable` that leaves nothing referencing the service
    lets systemd forget it ran at all. The journal does not forget, which is the
    whole reason the audit argument rests on it.
    """
    result = run("journalctl", f"_UID={uid}", *(["--since", since] if since else []),
                 "-n", "1", "-o", "short-unix", "--no-pager")
    if not result.ok or not result.out:
        return None
    stamp = result.out.split(None, 1)[0]
    try:
        return float(stamp)
    except ValueError:
        return None


def journal(uid: int, lines: int = 10, follow: bool = False,
            since: str | None = None) -> Result | int:
    """The journal for a uid, from `since` (a principal's valid_from: a reused uid
    has an earlier holder's lines before that). Following replaces this process."""
    args = ["journalctl", f"_UID={uid}", *(["--since", since] if since else []),
            "-n", str(lines), "--no-pager"]
    if follow:
        journalctl = shutil.which("journalctl") or "/usr/bin/journalctl"
        os.execv(journalctl, [journalctl, *args[1:], "-f"])
    return run(*args)
