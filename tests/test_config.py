"""Settings resolution and where an agent program comes from.

The precedence exists so that a machine can set a default without taking the
choice away from the operator, and the search order exists so that replacing the
reference agent never means editing this repo.
"""

import os

import pytest

from fleetix import paths
from fleetix.config import Config, load, parse_secret


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("FLEETIX_MACHINE_CONFIG", str(tmp_path / "etc/config.toml"))
    (tmp_path / "etc").mkdir()
    paths.user_config_dir().mkdir(parents=True)
    for key in [k for k in os.environ if k.startswith("FLEETIX_")]:
        if key != "FLEETIX_MACHINE_CONFIG":
            monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_defaults_need_no_files(dirs):
    config = load()
    assert config.registry_path == paths.DEFAULT_REGISTRY
    assert config.uid_min, config.uid_max == (40000, 40999)
    assert config.sources == []


def test_the_operator_overrides_the_machine(dirs):
    paths.machine_config_file().write_text('restart_sec = 30\nshared_dir = "/srv/fleet"\n')
    paths.user_config_file().write_text("restart_sec = 60\n")
    config = load()
    assert config.restart_sec == 60
    assert str(config.shared_dir) == "/srv/fleet"   # untouched keys still apply
    assert len(config.sources) == 2


def test_the_environment_overrides_both(dirs, monkeypatch):
    paths.user_config_file().write_text("restart_sec = 60\n")
    monkeypatch.setenv("FLEETIX_RESTART_SEC", "90")
    assert load().restart_sec == 90


def test_uid_range_is_a_pair(dirs):
    paths.user_config_file().write_text("uid_range = [50000, 50999]\n")
    config = load()
    assert (config.uid_min, config.uid_max) == (50000, 50999)


def test_paths_are_expanded(dirs):
    paths.user_config_file().write_text('registry_path = "~/somewhere/principals.yaml"\n')
    assert "~" not in str(load().registry_path)


def test_a_secret_comes_from_the_configured_command(dirs):
    config = Config(secret_command="printf %s-value {name}")
    assert config.secret("TOKEN") == "TOKEN-value"


def test_an_empty_secret_is_fatal(dirs):
    """A principal provisioned with an empty credential runs and fails every
    tick, which is the failure that is hardest to see."""
    config = Config(secret_command="printf %s ")
    with pytest.raises(RuntimeError, match="empty"):
        config.secret("TOKEN")


def test_a_missing_secret_command_is_reported_clearly(dirs):
    config = Config(secret_command="no-such-secret-tool get {name}")
    with pytest.raises(RuntimeError, match="not found"):
        config.secret("TOKEN")


def test_a_credential_names_the_variable_and_the_secret_behind_it():
    """`WILD_LIFE_WORKER_TOKEN` was hardcoded because these two were conflated:
    the variable an agent reads is not the secret it is fetched from."""
    assert parse_secret("DOCKET_TICKET=AGENT_X_TICKET") == ("DOCKET_TICKET", "AGENT_X_TICKET")
    assert parse_secret("ANTHROPIC_API_KEY") == ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")


def test_a_malformed_credential_is_refused():
    for bad in ("=SECRET", "NAME="):
        with pytest.raises(ValueError, match="NAME=SECRET"):
            parse_secret(bad)


def test_the_unit_records_why_it_stopped_where_the_operator_can_read_it():
    from pathlib import Path

    from fleetix.config import Config
    from fleetix.provision import EXIT_RECORD, UNARMED_MARKER, render_unit

    unit = render_unit(Config(state_dir=Path("/var/lib/fleetix/state")), "planner", 10)
    assert f"/var/lib/fleetix/state/planner/{EXIT_RECORD}" in unit
    assert UNARMED_MARKER in unit
    # systemd would expand these itself, before the shell ever saw them.
    assert "$$SERVICE_RESULT" in unit and "%%s" in unit
    assert "ExecStopPost=-" in unit   # a failed record must not fail the unit
