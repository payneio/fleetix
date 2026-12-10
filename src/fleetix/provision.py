"""Giving a principal a uid, a home, a credential and a user manager — and taking
it away again: retiring stops it and keeps the uid held; purging removes
everything that carries the uid and frees it.

What provisioning produces is an account that comes up when the machine does and
runs `~/agent`. It does not produce a working agent: `~/agent` is written once,
as a stub that says so, and whoever installs an agent replaces it. Fleetix never
writes that file again.

The uid is not an argument. It comes from `registry.candidate()`, and the row is
written only once `useradd` has succeeded, so a failed provision spends nothing.
See `docs/uid-policy.md`.
"""

from __future__ import annotations

import grp
import pwd
import re
import shlex
import subprocess
from dataclasses import dataclass, field
import shutil
from datetime import date
from pathlib import Path
from typing import Callable

from fleetix import subids, sysops
from fleetix.config import Config
from fleetix.registry import Principal, Registry

Emit = Callable[[str], None]


def _noop(_: str) -> None:
    return None


#: Exit 78 is EX_CONFIG, and the unit treats it as "do not bother restarting me".
#: The unarmed stub uses it, and an agent that finds its own configuration broken
#: should too. Rate cannot tell a crash loop from a healthy one: a restart is
#: paced by RestartSec either way, so an agent that dies instantly and one that
#: polls every minute look identical to a start limiter. The exit code can.
NO_RESTART_STATUS = 78

#: On line 2 of `~/agent` for as long as nothing has been installed there. It is
#: how `fleetix ls` tells a principal nobody has armed yet from one that is
#: broken, and how an installer can tell it is not about to overwrite somebody's
#: work. Fleetix looks for it and never for anything else in that file.
UNARMED_MARKER = "# fleetix:unarmed"

#: Exits 78 (EX_CONFIG), which the unit is told not to restart. A stub that slept
#: would look like a working agent; one that exited 1 would be restarted every
#: RestartSec forever, writing to the journal and doing nothing. Neither is
#: honest. This stops, and stays stopped, and says why.
STUB = f"""\
#!/usr/bin/env bash
{UNARMED_MARKER}
# No agent installed for {{name}}. This file is yours — replace it.
#
# It is what the unit starts, and it is expected to keep running: if it exits it
# is started again after RestartSec. Exit {NO_RESTART_STATUS} to say "do not
# bother" — that is what the line below does, which is why an unarmed principal
# stops instead of looping. Whatever you put here decides everything fleetix
# does not: what runs, what it talks to, and how often.
#
# See fleetix docs/agents.md.
echo "no agent installed for {{name}}: replace ~/agent" >&2
exit {NO_RESTART_STATUS}
"""

#: Contract-level and nothing else: the credential file, and the program. No
#: `Environment=` — every URL, directory and runtime choice belongs in `~/agent`,
#: which is the principal's. The unit deciding any of it is the mistake this
#: whole design exists to avoid.
SERVICE_TEMPLATE = """\
[Unit]
Description=Fleetix principal {name}
# A backstop for an agent that dies for some *other* reason. Wide enough that a
# program using the restart as its schedule never trips it, tight enough that
# something failing every {restart_sec}s stops within minutes instead of writing
# to the journal forever. An agent nobody can see stop is the oldest scar here.
StartLimitIntervalSec=600
StartLimitBurst=20

[Service]
EnvironmentFile=%h/.config/fleet/env
ExecStart=%h/agent
Restart=always
RestartSec={restart_sec}
RestartPreventExitStatus={no_restart}
NoNewPrivileges=true
# Group-writable by default. In its own home the group is the principal's own, so
# this exposes nothing; in shared space — a declaration it writes under
# /srv/fleet/declared — the group is the operators', and without this an agent
# produces work its operator can read and cannot edit. Credential files are
# written with an explicit mode and are unaffected.
UMask=0002
# Why it stopped, where the operator can read it without sudo. The kernel says
# whether anything runs; only systemd knows whether the last exit was a failure
# or the stub saying nothing is installed, and asking systemd means asking this
# principal's own bus. So the unit says, once per stop, in a file of its own.
# The principal can edit this line, so it is an account, not evidence: liveness
# is always read from the kernel, and this only explains a stop.
ExecStopPost=-/bin/sh -c 'umask 022; f={state_dir}/{name}/{record}; \\
  grep -qF "{marker}" %h/agent && u=1 || u=0; \\
  printf "result=%%s\\ncode=%%s\\nstatus=%%s\\nunarmed=%%s\\nat=%%s\\n" \\
    "$$SERVICE_RESULT" "$$EXIT_CODE" "$$EXIT_STATUS" "$$u" "$$(date +%%s)" \\
    > "$$f.new" && mv "$$f.new" "$$f"'
# No PrivateTmp. It was here, and it was worse than nothing: an unprivileged
# user manager needs a user namespace to build that mount namespace, this box
# denies them (Ubuntu 24.04, kernel.apparmor_restrict_unprivileged_userns=1),
# so systemd reported PrivateTmp=yes while a file written to the "private" /tmp
# stayed visible in the shared one. It cost something too — Chrome's SUID
# sandbox aborted under it, reproducibly, so a principal could not drive a
# browser. A protection that is not real and breaks a real workload is a bad
# trade twice over. Isolation here comes from the uid and a 0700 home, which
# `fleetix doctor` re-tests.

[Install]
WantedBy=default.target
"""

UNIT = "fleet-agent.service"

def home_of(name: str) -> Path:
    """A principal's home. One place, so nothing guesses it differently."""
    return Path(f"/home/{name}")


#: Never granted to the operator group, whatever else a home contains. These hold
#: credentials that are fleetix's and the agent's own.
OPERATOR_SKIPS = (".config/fleet", ".docket")


def own_group(name: str) -> str:
    """A principal's own group. Files written into its home inherit this through
    the set-gid bit, so an operator's writes land usable by the principal."""
    return f"p-{name}"


#: The file under `state_dir/<name>/` that the unit's ExecStopPost writes.
EXIT_RECORD = "last-exit"

#: Paths a principal must not be able to read. Checked at provision time and by
#: `fleetix doctor` — an isolation claim nobody re-tests is an assumption.
FORBIDDEN = ("/home/payne", "/home/payne/.wildpc/secrets", "/data")


def spec(variable: str, secret: str) -> str:
    """How a credential is recorded: the variable, and the secret behind it.

    `ANTHROPIC_API_KEY` when they are the same name, `DOCKET_TICKET=AGENT_X_TICKET`
    when they are not. The registry answers both "what can this agent reach" and
    "where do I go to rotate it", and one of those was unanswerable when the
    variable name was hardcoded.
    """
    return secret if variable == secret else f"{variable}={secret}"


def is_unarmed(agent_file: str | None) -> bool:
    return bool(agent_file) and UNARMED_MARKER in agent_file


def ensure_shared_dir(config: Config, emit: Emit = _noop) -> None:
    """A place every principal can read, and none can write.

    That is the whole of it. A 0700 home is unreachable from another uid, so a
    fleet needs somewhere shared; root owns it so nothing one principal edits is
    something another principal runs. Fleetix puts nothing in it.
    """
    if not sysops.group_exists(config.group):
        sysops.sudo("groupadd", "-g", str(config.gid), config.group)
        emit(f"created group {config.group} (gid {config.gid})")
    sysops.sudo("install", "-d", "-o", "root", "-g", config.group, "-m", "0755",
                str(config.shared_dir))


def ensure_ops(config: Config, emit: Emit = _noop) -> None:
    """The group, the socket directory and the units `fleetixd` needs.

    Without these every operation needs sudo, which an agent cannot use at all.
    Membership of the group is the whole authority; nothing here grants it.
    """
    sysops.ensure_group(config.ops_group)
    sysops.sudo("install", "-d", "-o", "root", "-g", "root", "-m", "0755", "/run/fleetix")

    units = Path(__file__).resolve().parents[2] / "units"
    # A system path first, and only then whatever is on PATH. root runs this, so
    # a binary anyone else can write is root for them — and running `init` from a
    # checkout puts that checkout's venv at the front of PATH, which is exactly
    # when the wrong answer is easiest to pick.
    binary = next(
        (str(candidate) for candidate in (Path("/usr/local/bin/fleetixd"),
                                          Path("/usr/bin/fleetixd"))
         if candidate.is_file()),
        shutil.which("fleetixd") or "/usr/local/bin/fleetixd",
    )
    for unit in ("fleetixd.socket", "fleetixd@.service"):
        source = units / unit
        if not source.is_file():
            emit(f"!! {source} missing — install the units by hand")
            continue
        text = source.read_text().replace("@FLEETIXD@", binary)
        sysops.write_privileged(Path("/etc/systemd/system") / unit, text, "root:root", "0644")
    sysops.sudo("systemctl", "daemon-reload", check=False)
    sysops.sudo("systemctl", "enable", "--now", "fleetixd.socket", check=False)
    emit(f"fleetixd listening on /run/fleetix/fleetixd.sock for {config.ops_group}")


def ensure_state_dir(config: Config, name: str) -> None:
    """`state_dir/<name>`, which only that principal writes and anyone reads.

    What goes in it is an exit status and a timestamp — nothing worth hiding, and
    the operator reading it without `sudo` is the point.
    """
    sysops.sudo("install", "-d", "-o", "root", "-g", "root", "-m", "0755",
                str(config.state_dir))
    sysops.sudo("install", "-d", "-o", name, "-g", config.group, "-m", "0755",
                str(config.state_dir / name))


def render_unit(config: Config, name: str, restart_sec: int) -> str:
    return SERVICE_TEMPLATE.format(
        name=name, restart_sec=restart_sec, no_restart=NO_RESTART_STATUS,
        state_dir=config.state_dir, record=EXIT_RECORD, marker=UNARMED_MARKER,
    )


@dataclass
class Provisioner:
    config: Config
    registry: Registry
    name: str
    #: (variable name, secret name) pairs — see config.parse_secret.
    secrets: list[tuple[str, str]] = field(default_factory=list)
    principal_id: str | None = None
    restart_sec: int | None = None
    description: str | None = None
    notes: str | None = None
    #: A throwaway: retiring it purges it, and its uid is free again at once.
    scratch: bool = False
    emit: Emit = _noop

    def _uid(self) -> int:
        return self.registry.candidate(
            uid_min=self.config.uid_min, uid_max=self.config.uid_max,
            quarantine_days=self.config.quarantine_days,
        )

    def _block(self, uid: int) -> subids.Block:
        return subids.block_for(self.config, uid, self.name)

    def _block_problems(self, uid: int) -> list[str]:
        block = self._block(uid)
        problems = []
        for path in (subids.SUBUID, subids.SUBGID):
            for other in subids.conflicts(block, subids.read(path)):
                problems.append(
                    f"subordinate ids {block.start}–{block.end} for uid {uid} overlap "
                    f"{other.owner}'s {other.start}–{other.end} in {path}"
                )
        return problems

    @property
    def _restart_sec(self) -> int:
        return self.restart_sec if self.restart_sec is not None else self.config.restart_sec

    # ------------------------------------------------------------ pre-flight

    def check(self) -> list[str]:
        """Everything that can be known before anything is changed.

        Run before anything is changed. Nothing is recorded until the account
        exists, but a refusal here is clearer than one from useradd.
        """
        problems = []
        existing = self.registry.get(self.name)
        if existing is not None and not existing.purged:
            problems.append(f"{self.name} is already in the registry")
        try:
            problems += self._block_problems(self._uid())
        except Exception as exc:  # noqa: BLE001 — a PolicyError, said plainly
            problems.append(str(exc))
        if sysops.uid_of(self.name) is not None:
            problems.append(f"an account named {self.name} already exists")
        for _, secret in self.secrets:
            try:
                self.config.secret(secret)
            except RuntimeError as exc:
                problems.append(str(exc))
        return problems

    def describe(self) -> list[str]:
        """What a run would do, in order. `--plan` prints this and stops."""
        uid = self._uid()
        block = self._block(uid)
        home = f"/home/{self.name}"
        names = ", ".join(name for name, _ in self.secrets) or "none"
        return [
            f"ensure {self.config.shared_dir} exists (root:{self.config.group} 0755)",
            f"useradd -u {uid} -g {self.config.group} -m -d {home}, subordinate ids "
            f"{block.start}–{block.end}",
            f"record uid {uid} for {self.name}"
            + (" (scratch: retiring it purges it)" if self.scratch else "")
            + " — only once the account exists",
            f"groupadd {own_group(self.name)}; chgrp it {home}; chmod 2770 {home}",
            f"setfacl g:{self.config.ops_group}:rwx (and default) on {home}",
            f"loginctl enable-linger {self.name}",
            f"write {home}/.config/fleet/env 0600 with {names}",
            f"write {home}/agent 0700 — an unarmed stub; replace it to install an agent",
            f"write {home}/.config/systemd/user/{UNIT} (Restart=always, "
            f"RestartSec={self._restart_sec}, WantedBy=default.target)",
            f"enable and start {UNIT} as {self.name}",
            "verify isolation: " + ", ".join(FORBIDDEN),
        ]

    # ------------------------------------------------------------ the run

    def run(self) -> Principal:
        cfg, name = self.config, self.name
        home = home_of(name)

        # Credentials are read before the account exists: a failure here should
        # not leave a half-provisioned principal behind.
        values = {var: cfg.secret(secret) for var, secret in self.secrets}

        ensure_shared_dir(cfg, self.emit)

        uid = self._uid()
        problems = self._block_problems(uid)
        if problems:
            raise sysops.Denied("; ".join(problems))
        block = self._block(uid)
        # No colon in the comment: useradd rejects it. Nothing is recorded until
        # this succeeds: a failed useradd used to spend a uid for good.
        sysops.sudo("useradd", "-u", str(uid), "-g", cfg.group, "-m", "-d", str(home),
                    *subids.useradd_args(block),
                    "-s", "/bin/bash", "-c", f"Fleetix principal {name}", name)
        self.registry.record(
            name, uid,
            principal_id=self.principal_id,
            agent="unarmed",
            credentials=[spec(var, name) for var, name in self.secrets],
            description=self.description,
            notes=self.notes,
            scratch=self.scratch,
        )
        self.emit(f"uid {uid}, subordinate ids {block.start}–{block.end}"
                  + (" (scratch)" if self.scratch else ""))

        # Its own group, and the home set-gid to it: anything an operator writes
        # into the home is then usable by the principal without a chown, which is
        # the one thing no amount of group membership can grant.
        own = own_group(name)
        sysops.ensure_group(own)
        sysops.add_to_group(name, own)
        sysops.sudo("chgrp", own, str(home))
        sysops.sudo("chmod", "2770", str(home))   # no *principal* reads another's
        # Operators reach in by ACL rather than by being in its group, so widening
        # who may operate never widens what the principals can see of each other.
        sysops.grant_acl(home, cfg.ops_group)
        sysops.sudo("loginctl", "enable-linger", name)  # its own `systemctl --user`
        self.emit(f"principal {name} (uid {uid}), home 2770 {name}:{own}, "
                  f"{cfg.ops_group} by ACL, lingering")

        ensure_state_dir(cfg, name)
        write_home(cfg, name, home, values, self._restart_sec, self.emit)

        if not sysops.await_user_manager(name):
            self.emit(f"!! {name}'s user manager did not come up — nothing is armed. "
                      f"Fix, then: fleetix resume {name}")
        else:
            enable_unit(name, self.emit)

        for path in FORBIDDEN:
            if sysops.is_readable_by(name, path):
                self.emit(f"!! READABLE {path} — isolation is nominal")
            else:
                self.emit(f"ok denied  {path}")

        person = self.registry.get(name)
        assert person is not None
        return person


def write_home(
    config: Config,
    name: str,
    home: Path,
    secrets: dict[str, str],
    restart_sec: int,
    emit: Emit = _noop,
) -> None:
    """The four things fleetix puts in a home: config dir, credentials, stub, unit."""
    group = config.group
    # `install -d` makes missing parents as root; without this the principal
    # cannot create anything of its own under ~/.config, and its runtime dies at
    # mkdir the first time it is given work and not one moment earlier.
    own = own_group(name)
    # 2755 and the principal's own group: anything an operator later writes under
    # ~/.config inherits a group the principal is in, which is the whole mechanism
    # that lets it use what it was given without anyone being able to chown.
    sysops.sudo("install", "-d", "-o", name, "-g", own, "-m", "2755",
                str(home / ".config"))
    # The home's default ACL does not carry here: a directory created with an
    # explicit mode has its ACL mask capped by that mode's group bits, so 0755
    # gives the operator group r-x and no write. An operator has to be able to
    # put a runtime's config under ~/.config, so grant it directly.
    sysops.grant_acl(home / ".config", config.ops_group)
    sysops.sudo("install", "-d", "-o", name, "-g", group, "-m", "0700",
                str(home / ".config/fleet"))
    sysops.write_privileged(
        home / ".config/fleet/env",
        "".join(f"{key}={value}\n" for key, value in secrets.items()),
        f"{name}:{group}", "0600",
    )
    emit(f"credentials — its own file, 0600: {', '.join(secrets) or 'none'}")

    sysops.write_privileged(home / "agent", STUB.format(name=name), f"{name}:{group}", "0700")
    emit(f"agent -> {home}/agent — unarmed. Replace it to install an agent.")

    write_unit(config, name, home, restart_sec)
    emit(f"its own systemd user manager (Restart=always, RestartSec={restart_sec})")


def write_unit(config: Config, name: str, home: Path, restart_sec: int) -> None:
    # Each level explicitly. `install -d` creates missing parents with root's
    # ownership and whatever umask is in force, which left `.config/systemd`
    # as root:root 0770 — so the principal could not traverse into its own unit
    # directory, systemd reported `fleet-agent.service does not exist`, and the
    # account lingered without ever running. The same trap `.config` already
    # guards against, one level deeper.
    for directory, mode in ((".config/systemd", "2755"), (".config/systemd/user", "2700")):
        sysops.sudo("install", "-d", "-o", name, "-g", own_group(name), "-m", mode,
                    str(home / directory))
    sysops.write_privileged(
        home / f".config/systemd/user/{UNIT}",
        render_unit(config, name, restart_sec),
        f"{name}:{config.group}", "0644",
    )


_RESTART_SEC = re.compile(r"^RestartSec=(\d+)\s*$", re.MULTILINE)


def rename(config: Config, registry: Registry, name: str, new: str,
           emit: Emit = _noop) -> Principal:
    """Rename a principal, keeping its uid.

    The account, the home, the group and the registry row all carry the label;
    the uid, the identity and everything the journal recorded do not move. The
    agent has to be stopped for it — `usermod` refuses while anything runs as
    that user, and a home cannot be moved out from under a running process.
    """
    person = registry.get(name)
    if person is None:
        raise sysops.Denied(f"no such principal: {name}")
    if sysops.uid_of(new) is not None:
        raise sysops.Denied(f"{new} already exists on this machine")

    sysops.as_user(name, "systemctl", "--user", "stop", UNIT)
    # The user manager holds the home open; usermod fails while it runs.
    sysops.sudo("loginctl", "terminate-user", name, check=False)
    sysops.await_no_processes(name)

    sysops.sudo("usermod", "-l", new, "-d", f"/home/{new}", "-m", name)
    sysops.sudo("groupmod", "-n", own_group(new), own_group(name), check=False)
    # usermod -l leaves the subordinate id blocks under the old name, and a block
    # nobody owns is one useradd may hand to someone else.
    for path in (subids.SUBUID, subids.SUBGID):
        text = sysops.read_privileged(path, max_bytes=1 << 20) or ""
        if any(b.owner == name for b in subids.parse(text)):
            sysops.write_privileged(path, subids.renamed(text, name, new), "root:root", "0644")
    old_state = config.state_dir / name
    if old_state.is_dir():
        sysops.sudo("mv", str(old_state), str(config.state_dir / new), check=False)
    sysops.sudo("loginctl", "enable-linger", new)

    renamed = registry.rename(name, new)
    write_unit(config, new, home_of(new), person_restart_sec(config, name, new))
    rewrite_home(config, new, emit)
    enable_unit(new, emit)
    emit(f"{name} -> {new}; uid {renamed.uid} did not move, and neither did its history")
    return renamed


def person_restart_sec(config: Config, old: str, new: str) -> int:
    """The RestartSec the old unit carried, so a rename does not quietly reset it."""
    existing = sysops.read_privileged(home_of(new) / f".config/systemd/user/{UNIT}")
    if existing:
        found = _RESTART_SEC.search(existing)
        if found:
            return int(found.group(1))
    return config.restart_sec


def rewrite_home(config: Config, name: str, emit: Emit = _noop) -> None:
    """Lay today's home layout over an older one, without disturbing its contents.

    Homes provisioned before operators existed are `0700 <name>:fleet`: nothing
    but the principal can reach them, so every operation needs sudo. This gives
    the principal its own group, sets the home set-gid to it so anything written
    in lands usable, and grants the operator group an ACL. Nothing inside is
    touched — modes on files stay whatever they were, which is why the 0600
    credential files remain the principal's alone.
    """
    home = home_of(name)
    if sysops.stat_privileged(home) is None:
        emit(f"!! {name}: no home at {home}")
        return
    own = own_group(name)
    sysops.ensure_group(own)
    sysops.add_to_group(name, own)
    sysops.sudo("chgrp", own, str(home))
    sysops.sudo("chmod", "2770", str(home))
    # Every directory, not just the top: a home made before operators existed has
    # subdirectories the agent created under its own umask, and the home's default
    # ACL only reaches ones made after it. The credential directories are skipped
    # — their 0700 modes would nullify the entry anyway, but relying on a mask to
    # withhold access is not the same as not granting it.
    skipped = {home / "/".join(part.split("/")) for part in OPERATOR_SKIPS}
    granted = 0
    for directory in [home, *(d for d in home.rglob("*") if d.is_dir())]:
        if any(directory == s or s in directory.parents for s in skipped):
            continue
        sysops.grant_acl(directory, config.ops_group)
        # Set-gid on *every* directory, not just the home. A file takes the
        # creating process's primary group unless the directory says otherwise —
        # so an operator writing into ~/.config/agent produced a file grouped to
        # the operators, which the principal is not in and could not read. It
        # failed at `source ~/.config/agent/env`, which is the first line of its
        # own loop.
        sysops.sudo("chgrp", own, str(directory), check=False)
        sysops.sudo("chmod", "g+s", str(directory), check=False)
        granted += 1
    emit(f"{name}: home 2770 {name}:{own}, {config.ops_group} by ACL "
         f"on {granted} director{'y' if granted == 1 else 'ies'}")
    uid = sysops.uid_of(name)
    if uid is not None:
        emit(f"   it must carry {own} before it can use what an operator writes. "
             f"A user unit inherits groups from its manager, so: "
             f"sudo systemctl restart user@{uid}.service")


def rewrite_unit(config: Config, name: str, emit: Emit = _noop) -> None:
    """Write today's unit over a principal's, keeping the RestartSec it was given.

    The unit is fleetix's file, unlike `~/agent`, so replacing it is fleetix's to
    do. A daemon-reload is enough: systemd takes the new ExecStopPost for the next
    stop without the agent being restarted to get it.
    """
    home = home_of(name)
    current = sysops.read_privileged(home / f".config/systemd/user/{UNIT}") or ""
    match = _RESTART_SEC.search(current)
    restart_sec = int(match.group(1)) if match else config.restart_sec
    ensure_state_dir(config, name)
    write_unit(config, name, home, restart_sec)
    reload = sysops.as_user(name, "systemctl", "--user", "daemon-reload")
    if reload.ok:
        emit(f"{name}: unit rewritten (RestartSec={restart_sec}) and reloaded; "
             "the agent was not restarted")
    else:
        emit(f"!! {name}: unit written but daemon-reload failed: {reload.err}")


def enable_unit(name: str, emit: Emit = _noop) -> None:
    """Arm the unit at boot and start it now.

    `enable` prints its failure and exits 0 when the bus is missing, so what it
    did is read back rather than assumed — that is how a principal came to exist,
    linger, and never once run.
    """
    sysops.as_user(name, "systemctl", "--user", "daemon-reload")
    result = sysops.as_user(name, "systemctl", "--user", "enable", "--now", UNIT)
    state = sysops.systemd_show(name, UNIT, "UnitFileState")
    if not result.ok or state.get("UnitFileState") != "enabled":
        emit(f"!! {UNIT} did not enable ({result.err or state}) — "
             f"run: fleetix resume {name}")
    else:
        emit(f"{UNIT} enabled; it comes up with the machine")


def retire(
    config: Config,
    registry: Registry,
    name: str,
    purge_home: bool = False,
    when: date | None = None,
    emit: Emit = _noop,
) -> Principal:
    """Stop a principal and close its row. The uid stays held until a purge; a
    scratch principal is purged here and then."""
    person = registry.get(name)
    if person is None or person.purged:
        raise sysops.Denied(f"no such principal in the registry: {name}")

    if sysops.uid_of(name) is not None:
        stop(name, emit)
        if person.scratch:
            pass  # purge below removes the account
        elif purge_home:
            if not sysops.await_no_processes(name):
                emit(f"!! something is still running as {name}; not removing the home")
            else:
                # Checked, not assumed. userdel refuses while a process is alive
                # and this used to swallow that, printing "removed" over a home
                # that was still there — a false claim in the one place that is
                # meant to be the record.
                result = sysops.sudo("userdel", "-r", name, check=False)
                if result.ok:
                    emit(f"removed /home/{name}. Anything it wrote elsewhere still "
                         f"carries uid {person.uid}; `fleetix purge {name}` finds it.")
                else:
                    emit(f"!! userdel failed, the home is still there: "
                         f"{result.err or result.out}")
        else:
            emit("account left in place; the unit is off. "
                 f"`fleetix purge {name}` removes it and frees uid {person.uid}.")

    retired = registry.retire(name, when=when)
    emit(f"valid_to {retired.valid_to}; uid {retired.uid} held until purged")
    if person.scratch:
        return purge(config, registry, name, leftovers="delete", when=when, emit=emit)
    return retired


def stop(name: str, emit: Emit = _noop) -> None:
    """Disable the unit, end the user manager, and stop lingering."""
    sysops.as_user(name, "systemctl", "--user", "disable", "--now", UNIT)
    sysops.sudo("loginctl", "disable-linger", name, check=False)
    sysops.sudo("loginctl", "terminate-user", name, check=False)
    emit(f"stopped {name}")


#: What purge may do with a file the principal left outside its home.
LEFTOVERS = ("refuse", "delete", "chown")


def purge(
    config: Config,
    registry: Registry,
    name: str,
    leftovers: str = "refuse",
    chown_to: str | None = None,
    when: date | None = None,
    emit: Emit = _noop,
) -> Principal:
    """Remove everything that carries a retired principal's ids, then free its uid.

    The account, home, mail spool, crontab, its own group, its subordinate id
    blocks, its fleetix state, and ACL entries naming it go unasked. Files it left
    elsewhere — owned by its uid, its group or any id in its blocks — are deleted
    from scratch space; anywhere else they stop the purge unless `leftovers` says
    to delete them or re-own them (`chown_to`, e.g. "payne:fleet-ops"), because
    an agent's output in /data may be the work it was for. Safe to run again: a
    purge that stopped picks up where it was.
    """
    if leftovers not in LEFTOVERS:
        raise sysops.Denied(f"leftovers must be one of {', '.join(LEFTOVERS)}")
    if leftovers == "chown" and not chown_to:
        raise sysops.Denied("re-owning leftovers needs an owner (user:group)")
    person = registry.get(name)
    if person is None:
        raise sysops.Denied(f"no such principal in the registry: {name}")
    if person.purged:
        raise sysops.Denied(f"{name} was already purged on {person.purged}")
    if person.active:
        raise sysops.Denied(f"{name} is not retired; retire it first")

    uid = person.uid
    own = own_group(name)
    gid = sysops.gid_of(own)
    blocks = [b for path in (subids.SUBUID, subids.SUBGID)
              for b in subids.read(path) if b.owner == name]
    account = sysops.name_of(uid)
    if account is not None and account != name:
        raise sysops.Denied(f"uid {uid} belongs to {account!r} on this machine, not {name}")

    # Stop it, then look, and only then remove anything: a purge that refuses
    # must leave every id where it was, or the next attempt can't search for it.
    if account is not None:
        stop(name, emit)
        sysops.sudo("pkill", "-KILL", "-u", str(uid), check=False)
        if not sysops.await_no_processes(name):
            raise sysops.Denied(f"something is still running as {name}; not purging")
    # Its journal file goes to whoever holds the uid next, readable by them: close
    # it, so the next holder's lines start in a new file.
    sysops.sudo("journalctl", "--rotate", check=False)

    ids = Ids(uid=uid, gid=gid, blocks=sorted({(b.start, b.end) for b in blocks}))
    home = home_of(name)
    # Its home and its fleetix state are removed below whatever is found in them.
    mine = [home, config.state_dir / name]
    found = [f for f in scan(config, ids, skip=[str(p) for p in mine]) if f.path not in mine]
    owned = [f for f in found if f.owned]
    scratch = [f for f in owned if f.in_any(config.scan_scratch)]
    kept = [f for f in owned if f not in scratch]
    if kept and leftovers == "refuse":
        shown = "\n  ".join(f"{f.path}  ({f.why})" for f in kept[:20])
        more = f"\n  … and {len(kept) - 20} more" if len(kept) > 20 else ""
        raise sysops.Denied(
            f"{name} left {len(kept)} file(s) outside its home; nothing was removed "
            f"and uid {uid} stays held:\n  {shown}{more}\n"
            "Pass --delete-leftovers or --chown-leftovers USER:GROUP, or move them first."
        )

    if account is not None:
        sysops.sudo("crontab", "-r", "-u", name, check=False)
        result = sysops.sudo("userdel", "-r", name, check=False)
        # 12 is "could not remove the home": the account is gone, the home is
        # dealt with below. Anything that leaves the account is a failure.
        if not result.ok and sysops.name_of(uid) is not None:
            raise sysops.Denied(f"userdel {name} failed: {result.err or result.out}")
        emit(f"removed the account and /home/{name}")
    if sysops.stat_privileged(home) is not None:
        sysops.sudo("rm", "-rf", "--one-file-system", str(home), check=False)
    for path in (subids.SUBUID, subids.SUBGID):
        text = sysops.read_privileged(path, max_bytes=1 << 20) or ""
        if any(b.owner == name for b in subids.parse(text)):
            sysops.write_privileged(path, subids.without(text, name), "root:root", "0644")
    if blocks:
        emit("released subordinate ids " + ", ".join(f"{a}–{b}" for a, b in ids.blocks))
    if gid is not None:
        sysops.sudo("groupdel", own, check=False)
        emit(f"removed group {own} ({gid})")
    sysops.sudo("rm", "-rf", "--one-file-system", str(config.state_dir / name), check=False)

    acls = [f for f in found if f.acl]
    for leftover in acls:
        sysops.sudo("setfacl", *leftover.acl_removals(), str(leftover.path), check=False)
    if acls:
        emit(f"removed {len(acls)} ACL entr{'y' if len(acls) == 1 else 'ies'} naming it")
    for leftover in _deepest_first(scratch):
        sysops.sudo("rm", "-rf", "--one-file-system", str(leftover.path), check=False)
    if scratch:
        emit(f"deleted {len(scratch)} file(s) it left in scratch space")
    if kept and leftovers == "delete":
        for leftover in _deepest_first(kept):
            sysops.sudo("rm", "-rf", "--one-file-system", str(leftover.path), check=False)
        emit(f"deleted {len(kept)} file(s) it left elsewhere")
    elif kept:
        for leftover in kept:
            sysops.sudo("chown", "-h", str(chown_to), str(leftover.path), check=False)
        emit(f"re-owned {len(kept)} file(s) it left elsewhere to {chown_to}")

    # Only what was found needs checking again: the disks were just searched, and a
    # second full search doubled a purge's time for nothing it could find.
    remaining = [f for f in recheck([f.path for f in found], ids) if f.owned or f.acl]
    if remaining:
        raise sysops.Denied(
            f"still carrying {name}'s ids after cleanup: "
            + ", ".join(str(f.path) for f in remaining[:10])
        )
    purged = registry.purge(name, when=when)
    free = "now" if person.scratch else f"after {config.quarantine_days} days"
    emit(f"purged: nothing on the machine carries uid {uid}; it is free {free}")
    return purged


@dataclass(frozen=True)
class Ids:
    uid: int
    gid: int | None
    #: Subordinate id ranges (first, last), for uid and gid alike.
    blocks: list[tuple[int, int]]

    def uids(self) -> list[tuple[int, int]]:
        """Ranges a file's owner may not fall in."""
        return [(self.uid, self.uid), *self.blocks]

    def gids(self) -> list[tuple[int, int]]:
        """Ranges a file's group may not fall in. Not the uid: a group can have
        that number and belong to someone else."""
        return ([(self.gid, self.gid)] if self.gid is not None else []) + list(self.blocks)


@dataclass(frozen=True)
class Leftover:
    path: Path
    owned: bool = False
    #: ACL entries naming its ids, as getfacl prints them ("user:40012:rwx").
    acl: tuple[str, ...] = ()
    #: What matched, for a person reading a refusal: "uid 40009", "gid 584788".
    why: str = ""

    def in_any(self, roots: list[str]) -> bool:
        return any(self.path == Path(r) or Path(r) in self.path.parents for r in roots)

    def acl_removals(self) -> list[str]:
        """setfacl arguments removing each entry; `default:` names the default ACL
        per entry (a bare -d would apply to every entry in the call)."""
        out = []
        for entry in self.acl:
            out += ["-x", entry.rsplit(":", 1)[0]]
        return out


def _deepest_first(items: list[Leftover]) -> list[Leftover]:
    return sorted(items, key=lambda f: len(f.path.parts), reverse=True)


def _prune(config: Config, skip: list[str] | None = None) -> list[str]:
    prune: list[str] = []
    for path in [*config.scan_prune, *(skip or [])]:
        prune += (["-o"] if prune else []) + ["-path", path]
    return ["(", *prune, ")", "-prune", "-o"]


def find_args(config: Config, root: str, ids: Ids, skip: list[str] | None = None) -> list[str]:
    """`find` over one filesystem for anything owned by these ids, printing
    "uid gid path" so a match can be judged (see `owned_by`)."""
    tests: list[str] = []
    for kind, ranges in (("uid", ids.uids()), ("gid", ids.gids())):
        for low, high in ranges:
            test = ([f"-{kind}", str(low)] if low == high
                    else [f"-{kind}", f"+{low - 1}", f"-{kind}", f"-{high + 1}"])
            tests += (["-o"] if tests else []) + ["("] + test + [")"]
    return ["find", root, "-xdev", *_prune(config, skip), "(", *tests, ")",
            "-printf", "%U %G %p\\0"]


def owned_by(ids: Ids, uid: int, gid: int, known_uids: set[int],
             known_gids: set[int]) -> str:
    """Why a file is the principal's, or "" if it isn't.

    Its uid and its own group always count. An id inside a subordinate block
    counts only if no account or group has that number: useradd's old blocks
    came from a window that also holds system ids (snapd's snap_daemon is
    584788), and a file of theirs is not the principal's.
    """
    if uid == ids.uid:
        return f"uid {uid}"
    if ids.gid is not None and gid == ids.gid:
        return f"gid {gid}"
    for low, high in ids.blocks:
        if low <= uid <= high and uid not in known_uids:
            return f"uid {uid}, in its block"
        if low <= gid <= high and gid not in known_gids:
            return f"gid {gid}, in its block"
    return ""


def acl_command(config: Config, root: str, skip: list[str] | None = None) -> list[str]:
    """Every file under one filesystem with an extended ACL, as getfacl prints it.

    `getfacl -R` can't skip a directory, so `find` walks (with the same prunes)
    and getfacl reads; `-s` prints only files whose ACL is more than their mode.
    """
    walk = shlex.join(["find", root, "-xdev", *_prune(config, skip), "-print0"])
    return ["sh", "-c", f"{walk} | xargs -0 -r getfacl -n -s -p -- 2>/dev/null"]


def acl_entries(text: str, ids: Ids) -> dict[Path, tuple[str, ...]]:
    """From `getfacl -R -n -s -p` output: each file's entries naming these ids."""
    def ours(kind: str, number: str) -> bool:
        ranges = ids.uids() if kind == "user" else ids.gids()
        return number.isdigit() and any(lo <= int(number) <= hi for lo, hi in ranges)

    found: dict[Path, list[str]] = {}
    current: Path | None = None
    for line in text.splitlines():
        if line.startswith("# file: "):
            current = Path(line[len("# file: "):])
            continue
        parts = line.split(":")
        if current is None or len(parts) < 3:
            continue
        kind = parts[1] if parts[0] == "default" else parts[0]
        qualifier = parts[2] if parts[0] == "default" else parts[1]
        if kind in ("user", "group") and ours(kind, qualifier):
            found.setdefault(current, []).append(line.strip())
    return {path: tuple(entries) for path, entries in found.items()}


def _acl_stream(command: list[str], ids: Ids) -> dict[Path, tuple[str, ...]]:
    """Run a getfacl pipeline and keep only entries naming these ids, as it streams.

    Its output is every ACL under a filesystem — on this box, 1.4 GB held in
    memory when it was read whole.
    """
    proc = subprocess.Popen(["sudo", *command], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    found: dict[Path, tuple[str, ...]] = {}
    chunk: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        if line.startswith("# file: ") and chunk:
            found.update(acl_entries("".join(chunk), ids))
            chunk = []
        chunk.append(line)
    found.update(acl_entries("".join(chunk), ids))
    proc.wait()
    return found


def scan(config: Config, ids: Ids, skip: list[str] | None = None) -> list[Leftover]:
    """Everything under the scan roots that carries these ids, by owner or ACL."""
    known_uids = {e.pw_uid for e in pwd.getpwall()}
    known_gids = {g.gr_gid for g in grp.getgrall()}
    owned: dict[Path, str] = {}
    acl: dict[Path, tuple[str, ...]] = {}
    pruned = [*config.scan_prune, *(skip or [])]
    for root in config.scan_roots:
        if not Path(root).exists():
            continue
        result = sysops.sudo(*find_args(config, root, ids, skip), check=False)
        for record in result.out.split("\0"):
            parts = record.split(" ", 2)
            if len(parts) != 3:
                continue
            why = owned_by(ids, int(parts[0]), int(parts[1]), known_uids, known_gids)
            if why:
                owned[Path(parts[2])] = why
        command = acl_command(config, root, skip)
        for path, entries in _acl_stream(command, ids).items():
            if not any(path == Path(p) or Path(p) in path.parents for p in pruned):
                acl[path] = entries
    paths = sorted(set(owned) | set(acl))
    return [Leftover(p, owned=p in owned, acl=acl.get(p, ()),
                     why=owned.get(p) or "ACL " + ", ".join(acl.get(p, ())))
            for p in paths]


def recheck(paths: list[Path], ids: Ids) -> list[Leftover]:
    """The same questions as `scan`, asked of these paths only."""
    out = []
    for path in paths:
        if not sysops.sudo("test", "-e", str(path), check=False).ok and not \
                sysops.sudo("test", "-L", str(path), check=False).ok:
            continue
        stat = sysops.sudo("stat", "-c", "%u %g", str(path), check=False)
        owner, group = (int(x) for x in stat.out.split()) if stat.ok else (-1, -1)
        owned = bool(owned_by(ids, owner, group, {e.pw_uid for e in pwd.getpwall()},
                              {g.gr_gid for g in grp.getgrall()}))
        facl = sysops.sudo("getfacl", "-n", "-s", "-p", "--", str(path), check=False)
        entries = acl_entries(facl.out, ids).get(path, ())
        if owned or entries:
            out.append(Leftover(path, owned=owned, acl=entries))
    return out
