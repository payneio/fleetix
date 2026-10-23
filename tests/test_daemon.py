"""What fleetixd will and will not be asked to do.

The daemon runs as root on behalf of callers who are not, so its security is
entirely in what it refuses before acting. These are the refusals, including the
two that are easy to leave out: a secret arriving as a value rather than a name,
and a principal operating on itself.
"""

import pytest

from fleetix import daemon, sysops
from fleetix.config import Config
from fleetix.daemon import Caller, Refused


def _caller(uid=1000):
    return Caller(pid=1, uid=uid, gid=uid)


@pytest.mark.parametrize("name", [
    "sentry", "ci-watch", "a1",
])
def test_names_that_are_accounts_are_accepted(name):
    assert daemon._name({"name": name}) == name


@pytest.mark.parametrize("name", [
    "", "A", "1sentry", "-sentry", "sen try", "sentry/../root", "x" * 40,
    "sentry\n", None, 7,
])
def test_anything_that_is_not_an_account_name_is_refused(name):
    with pytest.raises(Refused):
        daemon._name({"name": name})


def test_secrets_are_names_not_values():
    """The one property that lets an unprivileged caller furnish a credentialed
    agent while holding no credential. A value here would be a secret travelling
    through a socket that promises never to carry one."""
    assert daemon._secrets({"secrets": ["ANTHROPIC_API_KEY=AGENT_X_KEY", "GITHUB_TOKEN"]}) == [
        ("ANTHROPIC_API_KEY", "AGENT_X_KEY"), ("GITHUB_TOKEN", "GITHUB_TOKEN"),
    ]
    for bad in (["sk-ant-00000000"], ["TOKEN=sk-ant-0000"], ["lowercase"],
                ["A B"], [""], "TOKEN", [1], ["TOKEN\n"]):
        with pytest.raises(Refused):
            daemon._secrets({"secrets": bad})


def test_a_description_may_not_smuggle_lines():
    assert daemon._description({"description": "Watches CI"}) == "Watches CI"
    assert daemon._description({}) is None
    for bad in ("two\nlines", "x" * 500, 7):
        with pytest.raises(Refused):
            daemon._description({"description": bad})


def test_principal_id_must_be_a_uuid():
    val = "7e1f8dc0-3cb0-468a-9633-f422a04237f8"
    assert daemon._principal_id({"principal_id": val}) == val
    assert daemon._principal_id({}) is None
    with pytest.raises(Refused):
        daemon._principal_id({"principal_id": "../../etc/passwd"})


def test_a_principal_may_not_operate_on_itself(monkeypatch):
    """Otherwise an agent could widen its own credentials or re-arm its own loop,
    and the change to what it is would be made by it, with nobody in the record."""
    monkeypatch.setattr(sysops, "uid_of", lambda n: 40001 if n == "researcher" else None)
    with pytest.raises(Refused, match="itself"):
        daemon._not_the_caller("researcher", _caller(uid=40001))
    daemon._not_the_caller("researcher", _caller(uid=1000))   # an operator may


def test_an_unknown_verb_is_refused(monkeypatch):
    monkeypatch.setattr(sysops, "uid_of", lambda n: None)
    with pytest.raises(Refused, match="unknown verb"):
        daemon.serve({"verb": "exec", "name": "sentry"}, _caller(), Config())
    with pytest.raises(Refused, match="unknown verb"):
        daemon.serve({"verb": "run", "name": "sentry", "argv": ["sh"]}, _caller(), Config())


def test_the_verb_set_is_closed():
    """No verb takes a command, and none knows what a harness is — that is what
    stops this growing an opinion every time a new assistant appears."""
    import inspect
    source = inspect.getsource(daemon.serve)
    assert '"provision", "secrets", "pause", "resume", "restart", "retire"' in source
    assert '"doctor"' in source and '"describe"' in source   # read-only, returns checks rather than running anything
    for forbidden in ("exec", "argv", "shell", "command"):
        assert f'"{forbidden}"' not in source
