"""Settings resolution and where an agent program comes from.

The precedence exists so that a machine can set a default without taking the
choice away from the operator, and the search order exists so that replacing the
reference agent never means editing this repo.
"""

import os

import pytest

from fleetix import paths
from fleetix.config import Config, load


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("FLEETIX_MACHINE_CONFIG", str(tmp_path / "etc/config.toml"))
    (tmp_path / "etc").mkdir()
    paths.user_config_dir().mkdir(parents=True)
    paths.user_agents_dir().mkdir()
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
    paths.machine_config_file().write_text('git_owner = "machine"\nshared_dir = "/srv/fleet"\n')
    paths.user_config_file().write_text('git_owner = "operator"\n')
    config = load()
    assert config.git_owner == "operator"
    assert str(config.shared_dir) == "/srv/fleet"   # untouched keys still apply
    assert len(config.sources) == 2


def test_the_environment_overrides_both(dirs, monkeypatch):
    paths.user_config_file().write_text('git_owner = "operator"\n')
    monkeypatch.setenv("FLEETIX_GIT_OWNER", "environment")
    assert load().git_owner == "environment"


def test_uid_range_is_a_pair(dirs):
    paths.user_config_file().write_text("uid_range = [50000, 50999]\n")
    config = load()
    assert (config.uid_min, config.uid_max) == (50000, 50999)


def test_paths_are_expanded(dirs):
    paths.user_config_file().write_text('registry_path = "~/somewhere/principals.yaml"\n')
    assert "~" not in str(load().registry_path)


def test_the_operators_agent_shadows_the_shipped_one(dirs):
    (paths.user_agents_dir() / "reference.sh").write_text("#!/bin/sh\n")
    config = Config()
    assert config.agent_source("reference").parent == paths.user_agents_dir()
    assert config.agents_available()["reference"].parent == paths.user_agents_dir()


def test_the_shipped_agent_is_found_when_the_operator_has_none(dirs):
    config = Config()
    assert config.agent_source("reference") == paths.package_agents_dir() / "reference.sh"


def test_the_library_is_not_an_agent(dirs):
    """docket.sh is sourced by agents; offering it as one would be a trap."""
    assert "docket" not in Config().agents_available()


def test_an_unknown_agent_says_where_it_looked(dirs):
    with pytest.raises(FileNotFoundError, match="agents"):
        Config().agent_source("nonexistent")


def test_an_agent_may_be_given_as_a_path(dirs, tmp_path):
    elsewhere = tmp_path / "experiment.sh"
    elsewhere.write_text("#!/bin/sh\n")
    assert Config().agent_source(str(elsewhere)) == elsewhere


def test_installed_names_keep_the_running_fleet_working(dirs):
    """Every ~/agent on this box execs /srv/fleet/<name>-agent. Renaming that
    would break a running principal, so the mapping is fixed."""
    config = Config()
    assert config.installed_name("reference") == "reference-agent"
    assert config.installed_name("coder.sh") == "coder-agent"
    assert config.installed_name("reference-agent") == "reference-agent"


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
