"""Where fleetix keeps things, and why each thing is kept there.

Three kinds of file, three homes:

* **The registry** is machine state. A uid is a fact about this box — provisioning
  is `sudo`, `journalctl _UID=` attributes machine-wide, and a second operator
  account must see the same allocations. So `/var/lib/fleetix/principals.yaml`,
  root-owned, not one operator's dotfile.
* **Settings** are the operator's, and XDG says where those live. A machine file
  at `/etc/fleetix/config.toml` may set defaults for everyone; the user file
  overrides it.
* **Agent programs** are the operator's too. `~/.config/fleetix/agents/` is
  searched before the ones shipped with the package, so replacing the reference
  agent never means editing this repo.
"""

from __future__ import annotations

import os
from pathlib import Path

MACHINE_CONFIG = Path("/etc/fleetix/config.toml")
DEFAULT_REGISTRY = Path("/var/lib/fleetix/principals.yaml")


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def user_config_dir() -> Path:
    return config_home() / "fleetix"


def user_config_file() -> Path:
    return user_config_dir() / "config.toml"


def machine_config_file() -> Path:
    return Path(os.environ.get("FLEETIX_MACHINE_CONFIG") or MACHINE_CONFIG)


def user_agents_dir() -> Path:
    return user_config_dir() / "agents"


def package_agents_dir() -> Path:
    """The agents shipped with fleetix — the reference agent and its library.

    Installed as package data; running from a checkout it is the repo's `agent/`.
    """
    packaged = Path(__file__).resolve().parent / "agent"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[2] / "agent"
