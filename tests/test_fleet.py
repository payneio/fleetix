"""The join, and the states it has to tell apart."""

from datetime import datetime, timedelta, timezone

from fleetix.fleet import Status, ago
from fleetix.provision import UNARMED_MARKER, STUB, is_unarmed
from fleetix.registry import Principal


def _status(**values):
    person = Principal(name="planner", uid=40002, valid_to=values.pop("valid_to", None))
    return Status(principal=person, **values)


def test_the_stub_fleetix_writes_is_recognised_as_unarmed():
    assert is_unarmed(STUB.format(name="planner"))


def test_anything_installed_over_it_is_not():
    assert not is_unarmed("#!/usr/bin/env bash\nexec /home/planner/harness/runner\n")
    assert not is_unarmed(None)
    assert not is_unarmed("")


def test_the_marker_is_what_is_looked_for_not_the_whole_file():
    """An installer may leave the stub's comments in place; the marker is the
    one thing fleetix reads, so removing it is what arming means."""
    edited = STUB.format(name="planner").replace(UNARMED_MARKER, "# armed by docket")
    assert not is_unarmed(edited)


def test_unarmed_outranks_the_failed_unit_it_causes():
    """The stub exits 78 on purpose, so systemd's start limit puts the unit in
    `failed`. Reporting that as a fault would report the absence of an agent as
    a broken one."""
    assert _status(account="planner", unarmed=True, unit_state="failed",
                   last_result="exit-code").health == "unarmed"


def test_health_reads_the_machine_not_the_registry():
    assert _status(account="planner", unit_state="active",
                   last_result="success").health == "ok"
    assert _status(account="planner", unit_state="inactive").health == "stopped"
    assert _status(account="planner", unit_state="failed").health == "failed"
    assert _status(account=None).health == "missing"


def test_a_unit_that_failed_stays_failed_while_it_restarts():
    """systemd resets `Result` to success the moment a unit starts activating. A
    check that happened to run then would call a principal that fails every time
    perfectly healthy."""
    assert _status(account="planner", unit_state="failed",
                   last_result="success").health == "failed"


def test_a_retired_principal_is_not_a_fault():
    assert _status(account=None, valid_to="2026-08-21").health == "retired"


def test_ago_says_something_at_every_scale():
    now = datetime.now(tz=timezone.utc)
    assert ago(None) == "—"
    assert ago(now - timedelta(seconds=9)).endswith("s ago")
    assert ago(now - timedelta(minutes=9)).endswith("m ago")
    assert ago(now - timedelta(hours=9)).endswith("h ago")
    assert ago(now - timedelta(days=9)).endswith("d ago")


def test_uptime_is_a_duration_not_a_point_in_the_past():
    """`3d ago` under a column headed UPTIME says the wrong thing about a
    service that has been up for three days."""
    from datetime import datetime, timedelta, timezone

    from fleetix.fleet import uptime

    assert uptime(datetime.now(tz=timezone.utc) - timedelta(days=3)) == "3d"
