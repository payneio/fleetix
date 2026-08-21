"""Giving a principal a uid, a home, a credential and a user manager — and taking
it away again without freeing the uid.

A port of `bin/fleetix-provision`, step for step, with its reasons kept: they are
the record of what went wrong the first time. What is new is that the uid is not
an argument any more. It comes from `registry.allocate()`, which checks the
registry and `passwd` and bumps `next_uid` in the same write — so the policy in
`docs/uid-policy.md` no longer depends on the operator remembering it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable

from fleetix import paths, sysops
from fleetix.config import Config
from fleetix.docket import Docket
from fleetix.registry import Principal, Registry

#: The runner the retired Wild PC jobs used: one shared script that knew every
#: runtime. `docs/contract.md` exists to forbid exactly that, and a copy left
#: installed is an invitation to depend on it again.
RETIRED_SHARED_RUNNER = "run-agent.sh"

Emit = Callable[[str], None]


def _noop(_: str) -> None:
    return None


AGENT_TEMPLATE = """\
#!/usr/bin/env bash
# The agent for {name}.
#
# fleetix says what work arrives and how it is reported (docs/contract.md).
# *This file* decides what actually runs — which is why the runtime is chosen
# here and not in the systemd unit. Substituting opencode for claude-code, pi, or
# anything else is an edit to this file, touching nothing shared.
export AGENT_RUNTIME={runtime}
export AGENT_MODEL={model}
exec {program} {name}
"""

SERVICE_TEMPLATE = """\
[Unit]
Description=Fleetix principal {name} — answer the inbox, run when there is work

[Service]
Type=oneshot
EnvironmentFile=%h/.config/fleet/env
Environment=AGENT_DIR=%h/workspace
Environment=WILD_LIFE_API_URL={api_url}
Environment=DOCKET_SOCK={docket_socket}
ExecStart=%h/agent
NoNewPrivileges=true
PrivateTmp=true
"""

TIMER_TEMPLATE = """\
[Unit]
Description=Fleetix principal tick

[Timer]
OnCalendar={schedule}
AccuracySec=10s

[Install]
WantedBy=timers.target
"""

#: Paths a principal must not be able to read. Checked at provision time and by
#: `fleetix doctor` — an isolation claim nobody re-tests is an assumption.
FORBIDDEN = ("/home/payne", "/home/payne/.wildpc/secrets", "/data")


def sync_shared(config: Config, emit: Emit = _noop) -> None:
    """Install the shared parts. Idempotent; safe to run any day.

    They live outside every home because a 0700 home is unreachable from another
    uid — that is the only reason `/srv/fleet` exists.
    """
    shared = config.shared_dir
    if not sysops.group_exists(config.group):
        sysops.sudo("groupadd", "-g", str(config.gid), config.group)
        emit(f"created group {config.group} (gid {config.gid})")
    sysops.sudo("install", "-d", "-o", "root", "-g", config.group, "-m", "0755",
                str(shared), str(shared / "bin"))

    for name, source in config.agents_available().items():
        target = shared / config.installed_name(name)
        sysops.sudo("install", "-o", "root", "-g", config.group, "-m", "0755",
                    str(source), str(target))
        emit(f"installed {source} -> {target}")

    # The inbox library both agents source. Not an agent, so it is installed
    # 0644 and by name rather than through the agent search path.
    library = next(
        (d / "docket.sh" for d in (paths.user_agents_dir(), paths.package_agents_dir())
         if (d / "docket.sh").is_file()),
        None,
    )
    if library is None:
        raise sysops.Denied("docket.sh not found on the agent search path")
    sysops.sudo("install", "-o", "root", "-g", config.group, "-m", "0644",
                str(library), str(shared / "docket.sh"))
    emit(f"installed {library} -> {shared / 'docket.sh'}")

    for runtime in config.runtime_binaries:
        source = Path(runtime).expanduser()
        if not source.is_file():
            continue
        target = shared / "bin" / source.name
        # Copied, not symlinked: a symlink cannot resolve through a 0700 parent.
        if not target.exists():
            sysops.sudo("install", "-o", "root", "-g", config.group, "-m", "0755",
                        str(source), str(target))
            emit(f"installed runtime {source.name}")

    stale = shared / RETIRED_SHARED_RUNNER
    if stale.exists():
        sysops.sudo("rm", "-f", str(stale))
        emit(f"removed {stale} — the shared runner the contract forbids")


@dataclass
class Provisioner:
    config: Config
    registry: Registry
    name: str
    token_secret: str
    extra_secrets: list[str] = field(default_factory=list)
    agent: str = "reference"
    runtime: str = "claude"
    model: str = "sonnet"
    party_person_id: str | None = None
    schedule: str = "*:0/1"
    workspace_src: Path | None = None
    notes: str | None = None
    emit: Emit = _noop

    # ------------------------------------------------------------ pre-flight

    def check(self) -> list[str]:
        """Everything that can be known before anything is changed.

        Run before a uid is taken. A uid spent on a run that failed at step three
        is spent forever, and while that is survivable it is not tidy.
        """
        problems = []
        if self.registry.get(self.name) is not None:
            problems.append(f"{self.name} is already in the registry")
        if sysops.uid_of(self.name) is not None:
            problems.append(f"an account named {self.name} already exists")
        try:
            self.config.agent_source(self.agent)
        except FileNotFoundError as exc:
            problems.append(str(exc))
        for secret in [self.token_secret, *self.extra_secrets]:
            try:
                self.config.secret(secret)
            except RuntimeError as exc:
                problems.append(str(exc))
        if not self.party_person_id:
            problems.append(
                "no --party given: docket cannot bind this uid to a party, and the "
                "principal will have to present a token like anything off-box "
                "(not fatal — pass --force to accept it)"
            )
        return problems

    def describe(self) -> list[str]:
        """What a run would do, in order. `--plan` prints this and stops."""
        uid = self.registry.next_uid
        home = f"/home/{self.name}"
        program = self.config.shared_dir / self.config.installed_name(self.agent)
        return [
            f"install shared parts to {self.config.shared_dir} (group {self.config.group})",
            f"allocate uid {uid} to {self.name} and bump next_uid to {uid + 1}",
            f"useradd -u {uid} -g {self.config.group} -m -d {home}",
            f"chmod 0700 {home}; loginctl enable-linger {self.name}",
            f"write {home}/.config/fleet/env 0600 with "
            f"{', '.join(['WILD_LIFE_WORKER_TOKEN', *self.extra_secrets])}",
            f"create {home}/workspace"
            + (f" from {self.workspace_src}" if self.workspace_src else ""),
            f"write {home}/agent execing {program} (runtime {self.runtime}, model {self.model})",
            f"write {home}/.config/systemd/user/fleet-agent.{{service,timer}} ({self.schedule})",
            f"register uid {uid} with docket as wild-life:person:{self.party_person_id or '<none>'}",
            f"enable and start fleet-agent.timer as {self.name}",
            "verify isolation: " + ", ".join(FORBIDDEN),
        ]

    # ------------------------------------------------------------ the run

    def run(self) -> Principal:
        cfg, name = self.config, self.name
        home = Path(f"/home/{name}")
        source = cfg.agent_source(self.agent)
        program = cfg.shared_dir / cfg.installed_name(self.agent)

        # Credentials are read before the account exists: a failure here should
        # not leave a half-provisioned principal behind.
        secrets = {"WILD_LIFE_WORKER_TOKEN": cfg.secret(self.token_secret)}
        for secret in self.extra_secrets:
            secrets[secret] = cfg.secret(secret)

        sync_shared(cfg, self.emit)

        uid = self.registry.allocate(
            name,
            principal_id=self.party_person_id,
            agent=f"{source.name} ({self.runtime}, {self.model}) — answers its docket inbox",
            credentials=[self.token_secret, *self.extra_secrets],
            notes=self.notes,
            uid_min=cfg.uid_min,
            uid_max=cfg.uid_max,
        )
        self.emit(f"allocated uid {uid} (never reused; next_uid is now {uid + 1})")

        # No colon in the comment: useradd rejects it.
        sysops.sudo("useradd", "-u", str(uid), "-g", cfg.group, "-m", "-d", str(home),
                    "-s", "/bin/bash", "-c", f"Fleetix principal {name}", name)
        sysops.sudo("chmod", "0700", str(home))       # no principal reads another's
        sysops.sudo("loginctl", "enable-linger", name)  # its own `systemctl --user`
        self.emit(f"principal {name} (uid {uid}), home 0700, lingering")

        # `install -d` makes missing parents as root; without this the principal
        # cannot create anything of its own under ~/.config, which is not what a
        # home that belongs to it means.
        sysops.sudo("install", "-d", "-o", name, "-g", cfg.group, "-m", "0755",
                    str(home / ".config"))
        sysops.sudo("install", "-d", "-o", name, "-g", cfg.group, "-m", "0700",
                    str(home / ".config/fleet"))
        sysops.write_privileged(
            home / ".config/fleet/env",
            "".join(f"{key}={value}\n" for key, value in secrets.items()),
            f"{name}:{cfg.group}",
            "0600",
        )
        self.emit(f"credentials — its own file, 0600: {', '.join(secrets)}")

        if self.workspace_src and not (home / "workspace").exists():
            sysops.sudo("cp", "-a", str(self.workspace_src), str(home / "workspace"))
            sysops.sudo("rm", "-f", str(home / "workspace/.lock"))
        else:
            sysops.sudo("install", "-d", str(home / "workspace"))
        sysops.sudo("chown", "-R", f"{name}:{cfg.group}", str(home / "workspace"))
        sysops.sudo("chmod", "-R", "go-rwx", str(home / "workspace"))
        self.emit(f"workspace -> {home}/workspace")

        # The principal's own file. Written once; never touched again — what runs
        # is decided here, not by the unit.
        sysops.write_privileged(
            home / "agent",
            AGENT_TEMPLATE.format(name=name, runtime=self.runtime, model=self.model,
                                  program=program),
            f"{name}:{cfg.group}",
            "0700",
        )
        self.emit(f"agent -> {home}/agent (execs {program})")

        sysops.sudo("install", "-d", "-o", name, "-g", cfg.group, "-m", "0700",
                    str(home / ".config/systemd/user"))
        # Contract-level environment ONLY. Nothing here may decide what runs.
        sysops.write_privileged(
            home / ".config/systemd/user/fleet-agent.service",
            SERVICE_TEMPLATE.format(name=name, api_url=cfg.wild_life_api_url,
                                    docket_socket=cfg.docket_socket),
            f"{name}:{cfg.group}", "0644",
        )
        sysops.write_privileged(
            home / ".config/systemd/user/fleet-agent.timer",
            TIMER_TEMPLATE.format(schedule=self.schedule),
            f"{name}:{cfg.group}", "0644",
        )
        self.emit("its own systemd user manager")

        self.register_with_docket(uid)

        if not sysops.await_user_manager(name):
            self.emit(f"!! {name}'s user manager did not come up — the timer is not "
                      f"armed. Fix and run: fleetix resume {name}")
        else:
            sysops.as_user(name, "systemctl", "--user", "daemon-reload")
            enabled = sysops.as_user(
                name, "systemctl", "--user", "enable", "--now", "fleet-agent.timer")
            # Checked, not assumed: `enable` prints its failure and exits 0 when
            # the bus is missing, which is how a principal comes to exist,
            # linger, and never tick.
            armed = sysops.systemd_show(name, "fleet-agent.timer", "ActiveState")
            if not enabled.ok or armed.get("ActiveState") != "active":
                self.emit(f"!! the timer did not arm ({enabled.err or armed}) — "
                          f"run: fleetix resume {name}")
            else:
                self.emit(f"started under uid {uid}; ticking on {self.schedule}")

        for path in FORBIDDEN:
            if sysops.is_readable_by(name, path):
                self.emit(f"!! READABLE {path} — isolation is nominal")
            else:
                self.emit(f"ok denied  {path}")

        person = self.registry.get(name)
        assert person is not None
        return person

    def register_with_docket(self, uid: int) -> None:
        """Tell docket which party this uid is.

        Best-effort by design: fleetix does not depend on docket, and a principal
        that cannot be registered still runs — it simply has no identity docket
        will vouch for, and must present a token like anything off-box.
        """
        if not self.party_person_id:
            self.emit("no party id — skipped docket registration")
            return
        register = Docket(self.config)
        token = register.token()
        if token is None:
            self.emit("no docket token — skipped registration")
            return
        import httpx

        try:
            response = httpx.put(
                f"{self.config.docket_url}/identities/{uid}",
                headers={"Authorization": f"Bearer {token}"},
                json={"uid": uid, "party": f"wild-life:person:{self.party_person_id}",
                      "label": self.name},
                timeout=5.0,
            )
        except httpx.HTTPError:
            self.emit("docket unreachable — principal will need a token instead")
            return
        if response.status_code == 200:
            self.registry.update(self.name, docket_identity="registered (uid -> party)")
            self.emit(f"registered with docket as wild-life:person:{self.party_person_id}")
        else:
            self.emit(f"docket refused the registration ({response.status_code})")


def revoke_with_docket(config: Config, uid: int, emit: Emit = _noop) -> str:
    """Tell docket the binding has ended.

    Docket revokes rather than deletes, for the same reason fleetix keeps the row:
    a move made in the past should still resolve to who made it. Leaving the
    binding live instead would let a uid that no longer exists — or, one day, a
    different account holding that number — still resolve to this party.
    """
    register = Docket(config)
    token = register.token()
    if token is None:
        emit("no docket token — the uid binding was left in place")
        return "left registered (no token)"
    import httpx

    try:
        response = httpx.delete(
            f"{config.docket_url}/identities/{uid}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
    except httpx.HTTPError:
        emit("docket unreachable — revoke the uid binding by hand")
        return "left registered (docket unreachable)"
    if response.status_code == 200:
        emit(f"docket revoked the binding for uid {uid}")
        return "revoked"
    if response.status_code == 404:
        emit("docket had no binding for this uid")
        return "never registered"
    emit(f"docket refused the revocation ({response.status_code})")
    return f"left registered (docket said {response.status_code})"


def retire(
    config: Config,
    registry: Registry,
    name: str,
    purge_home: bool = False,
    when: date | None = None,
    emit: Emit = _noop,
) -> Principal:
    """Stop a principal and close its row. The uid is not freed — there is no
    flag that will. See docs/uid-policy.md."""
    person = registry.get(name)
    if person is None:
        raise sysops.Denied(f"no such principal in the registry: {name}")

    if sysops.uid_of(name) is not None:
        sysops.as_user(name, "systemctl", "--user", "disable", "--now", "fleet-agent.timer")
        sysops.sudo("loginctl", "disable-linger", name, check=False)
        sysops.sudo("loginctl", "terminate-user", name, check=False)
        emit(f"stopped {name} (uid {person.uid})")

        if purge_home:
            sysops.sudo("userdel", "-r", name, check=False)
            emit(f"removed /home/{name} — but not what {name} wrote to shared paths, "
                 f"a git object store, /tmp or /run. Those keep owner {person.uid} "
                 f"with no passwd entry, which is exactly why {person.uid} must "
                 "never be reallocated.")
        else:
            emit("account left in place (pass --purge-home to remove it); the timer is off")

    outcome = revoke_with_docket(config, person.uid, emit)
    retired = registry.retire(name, when=when)
    registry.update(name, docket_identity=outcome)
    emit(f"valid_to {retired.valid_to}; uid {retired.uid} kept, forever")
    return retired
