"""Settings, and where an agent program comes from.

Resolution is most-specific-wins: environment, then the operator's
`~/.config/fleetix/config.toml`, then the machine's `/etc/fleetix/config.toml`,
then the defaults below.

`secret_command` is the one that earns its keep. The shell provisioner shelled
out to `wildpc secret get` directly, and Wild PC's own rule is that a program must
not depend on Wild PC. Keeping the same default behind a setting removes the
dependency without changing what happens on this box.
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
    shared_dir: Path = Path("/srv/fleet")
    group: str = "fleet"
    gid: int = 40000
    uid_min: int = 40000
    uid_max: int = 40999
    docket_url: str = "http://127.0.0.1:9006"
    docket_socket: str = "/run/docket/docket.sock"
    docket_token_secret: str = "DOCKET_TOKEN"
    wild_life_api_url: str = "http://localhost:9005"
    secret_command: str = "wildpc secret get {name}"
    git_owner: str = "payneio"
    #: Self-contained runtimes copied into <shared_dir>/bin for convenience. A
    #: 0700 home is unreachable from another uid, so a copy has to exist
    #: somewhere a principal can reach — see docs/contract.md. Nothing requires
    #: an agent to use them.
    runtime_binaries: list[str] = field(
        default_factory=lambda: [
            "~/.opencode/bin/opencode",
            "~/.local/bin/claude",
        ]
    )
    #: Where the config was read from, in the order applied. Reported by `doctor`.
    sources: list[Path] = field(default_factory=list)

    def secret(self, name: str) -> str:
        """The value of a named secret, via the configured command.

        Never logged, never written anywhere but the principal's own 0600 env
        file. A missing secret is fatal: provisioning a principal with an empty
        credential produces an agent that runs and fails every tick.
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

    def agent_source(self, name: str) -> Path:
        """The agent program called `name`, operator's dir first.

        Accepts a path as well as a name, so an agent can be tried from anywhere
        before it is worth keeping.
        """
        candidate = Path(name).expanduser()
        if candidate.is_file() and (candidate.is_absolute() or len(candidate.parts) > 1):
            return candidate.resolve()
        stem = name[:-3] if name.endswith(".sh") else name
        for directory in (paths.user_agents_dir(), paths.package_agents_dir()):
            found = directory / f"{stem}.sh"
            if found.is_file():
                return found
        raise FileNotFoundError(
            f"no agent named {stem!r} in {paths.user_agents_dir()} "
            f"or {paths.package_agents_dir()}"
        )

    def agents_available(self) -> dict[str, Path]:
        """Every agent program on the search path. The operator's shadow the shipped."""
        found: dict[str, Path] = {}
        for directory in (paths.package_agents_dir(), paths.user_agents_dir()):
            if not directory.is_dir():
                continue
            for item in sorted(directory.glob("*.sh")):
                if item.name == "docket.sh":  # the library, not an agent
                    continue
                found[item.stem] = item
        return found

    def installed_name(self, agent: str) -> str:
        """What the agent is called under the shared dir.

        `reference.sh` has been installed as `reference-agent` since the first
        principal, and every `~/agent` on this box execs that path. The mapping
        is preserved deliberately: renaming it would break a running fleet.
        """
        stem = Path(agent).stem
        return stem if stem.endswith("-agent") else f"{stem}-agent"


_TYPES = {f.name: f.type for f in fields(Config)}


def _coerce(key: str, value: object) -> object:
    kind = _TYPES.get(key)
    if kind == "Path":
        return Path(str(value)).expanduser()
    if kind == "int":
        return int(value)  # type: ignore[arg-type]
    if kind == "list[str]" and isinstance(value, str):
        return [part for part in value.split(":") if part]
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
