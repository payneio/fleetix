"""Settings.

Resolution is most-specific-wins: environment, then the operator's
`~/.config/fleetix/config.toml`, then the machine's `/etc/fleetix/config.toml`,
then the defaults below.

Note what is *not* here. No docket url, no api url, no list of runtimes. Fleetix
houses an agent; it does not know what the agent talks to or what it is written
in. The one integration point left is `secret_command`, and even that is a
command the operator names — the shell provisioner called `wildpc secret get`
directly, and Wild PC's own rule is that a program must not depend on Wild PC.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from fleetix import paths

#: Settings that may also be given as FLEETIX_<NAME> in the environment.
ENV_PREFIX = "FLEETIX_"


@dataclass
class Config:
    registry_path: Path = paths.DEFAULT_REGISTRY
    #: A place every principal can read, because a 0700 home is unreachable from
    #: another uid. Fleetix creates it and guarantees its modes; what goes in it
    #: is not fleetix's business. See docs/contract.md.
    shared_dir: Path = Path("/srv/fleet")
    #: Where each principal's unit records why it last stopped — the one fact
    #: about a principal the kernel does not publish, written where the operator
    #: can read it without `sudo`. See `provision.EXIT_RECORD`.
    state_dir: Path = Path("/var/lib/fleetix/state")
    group: str = "fleet"
    gid: int = 40000
    #: Operators and any agent that manages the fleet. Reaches every principal's
    #: home through an ACL, and (once fleetixd exists) its socket. A principal is
    #: never a member — that is what keeps one from reading another's home.
    ops_group: str = "fleet-ops"
    #: Where each principal is declared — `principal.toml` and a `home/` tree.
    #: Keep it in git: then what an agent *is* has a history, and rolling a
    #: change back is applying an older commit.
    declared_dir: Path = Path("/srv/fleet/declared")
    #: Principals that are *also* operators — an HR agent, typically. Each one can
    #: read every other principal's home, so being on this list is the decision to
    #: allow that, taken once and written down. `doctor` fails for any principal in
    #: the operator group that is not named here, because the way this dies quietly
    #: is a principal joining the group and nothing else about the fleet looking
    #: different.
    ops_principals: list[str] = field(default_factory=list)
    uid_min: int = 40000
    uid_max: int = 40999
    #: Where principals' subordinate id blocks start (/etc/subuid, /etc/subgid;
    #: what rootless containers map into). A principal's block is derived from
    #: its uid — subid_base + (uid - uid_min) * subid_count — so it can't collide
    #: and comes back with the uid. Above incus's root range (1,000,000 for a
    #: billion): login.defs' own window sat under it and ran out at 13 blocks.
    subid_base: int = 1_001_000_000
    subid_count: int = 65536
    #: Days a purged uid waits before it is handed out again (a scratch
    #: principal's waits none).
    quarantine_days: int = 30
    #: Where `purge` looks for anything a principal left behind. Each is searched
    #: on its own filesystem (-xdev).
    scan_roots: list[str] = field(default_factory=lambda: [
        "/", "/data", "/storage", "/tmp", "/dev/shm", "/run"])
    #: Not searched: places no principal can write (the operator's home is
    #: denied to them, and doctor re-tests that), kernel trees, and container
    #: storage, whose files belong to container id maps rather than principals.
    scan_prune: list[str] = field(default_factory=lambda: [
        "/proc", "/sys", "/home/payne", "/var/lib/incus", "/var/lib/docker",
        "/var/lib/containers", "/var/lib/snapd", "/snap", "/nix/store"])
    #: Where a leftover is deleted without asking: scratch space only.
    scan_scratch: list[str] = field(default_factory=lambda: [
        "/tmp", "/var/tmp", "/dev/shm", "/run"])
    #: How long systemd waits before starting `~/agent` again after it exits.
    #: Small by default: the agent is expected to keep running, so an exit is a
    #: fault rather than a schedule. An operator who wants the restart to *be*
    #: the schedule raises it.
    restart_sec: int = 10
    secret_command: str = "wildpc secret get {name}"
    #: Which secrets `fleetixd` will resolve into a principal's credential file.
    #: Naming a secret is most of the authority here: a caller who can furnish an
    #: agent can also make it print its own credentials, so "names, not values"
    #: stops casual handling rather than a determined operator. This is the fence
    #: that actually bounds it. Per-agent credentials match `AGENT_*`; a *shared*
    #: one an agent is allowed to hold has to be named here, which makes sharing
    #: it a decision written down rather than a thing that happened.
    secret_allow: list[str] = field(default_factory=lambda: ["AGENT_*"])
    #: Where the config was read from, in the order applied. Reported by `doctor`.
    sources: list[Path] = field(default_factory=list)

    def secret(self, name: str) -> str:
        """The value of a named secret, via the configured command.

        Never logged, never written anywhere but the principal's own 0600 env
        file. A missing secret is fatal: provisioning a principal with an empty
        credential produces an agent that runs and fails every time.
        """
        cmd = [part.format(name=name) for part in shlex.split(self.secret_command)]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, check=True)
        except FileNotFoundError as exc:
            raise RuntimeError(f"secret_command not found: {cmd[0]}") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"could not read secret {name}: {(exc.stderr or '').strip()}"
            ) from exc
        value = out.stdout.strip()
        if not value:
            raise RuntimeError(f"secret {name} is empty")
        return value


_TYPES = {f.name: f.type for f in fields(Config)}


def _coerce(key: str, value: object) -> object:
    kind = _TYPES.get(key)
    if kind == "Path":
        return Path(str(value)).expanduser()
    if kind == "int":
        return int(value)  # type: ignore[arg-type]
    return value


def _apply(cfg: Config, data: dict, source: Path | None = None) -> None:
    uid_range = data.pop("uid_range", None)
    if uid_range:
        cfg.uid_min, cfg.uid_max = int(uid_range[0]), int(uid_range[1])
    for key, value in data.items():
        if key in _TYPES and key != "sources":
            setattr(cfg, key, _coerce(key, value))
    if source is not None:
        cfg.sources.append(source)


def load() -> Config:
    cfg = Config()
    for path in (paths.machine_config_file(), paths.user_config_file()):
        if path.is_file():
            _apply(cfg, tomllib.loads(path.read_text()), path)
    for key in _TYPES:
        env = os.environ.get(f"{ENV_PREFIX}{key.upper()}")
        if env:
            setattr(cfg, key, _coerce(key, env))
    return cfg


def parse_secret(spec: str) -> tuple[str, str]:
    """`NAME=SECRET`, or `SECRET` when the two are the same.

    The variable a principal reads and the secret it is fetched from are
    different names, and conflating them is how `WILD_LIFE_WORKER_TOKEN` came to
    be hardcoded in a program that has no business knowing what wild-life is.
    """
    name, sep, secret = spec.partition("=")
    if not sep:
        return name, name
    if not name or not secret:
        raise ValueError(f"expected NAME=SECRET, got {spec!r}")
    return name, secret
