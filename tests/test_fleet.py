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


# ------------------------------------------------------------ without sudo


def test_a_running_agent_is_ok_when_its_manager_could_not_be_asked():
    """The bug this guards: every sudo read failed in a shell with no_new_privs,
    each failure read as "nothing there", and live agents were listed as stopped.
    The kernel says it is running, and that needs no privilege."""
    assert _status(account="planner", running=True).health == "ok"


def test_a_failed_last_exit_is_failed_when_nothing_runs():
    record = {"result": "exit-code", "code": "exited", "status": "1"}
    assert _status(account="planner", running=False, last_exit=record).health == "failed"


def test_a_clean_stop_is_stopped():
    record = {"result": "success", "code": "killed", "status": "TERM"}
    assert _status(account="planner", running=False, last_exit=record).health == "stopped"
    assert _status(account="planner", running=False).health == "stopped"


def test_a_record_does_not_outvote_the_kernel():
    """The principal writes the record and could lie in it. Liveness is the
    kernel's to say."""
    record = {"result": "exit-code", "code": "exited", "status": "1"}
    assert _status(account="planner", running=True, last_exit=record).health == "ok"


def test_with_nothing_to_ask_it_says_so():
    assert _status(account="planner", running=None).health == "unknown"


def test_the_managers_own_answer_still_wins_when_there_is_one():
    assert _status(account="planner", running=True, unit_state="failed").health == "failed"


def test_a_running_agent_is_named_the_way_its_file_would_name_it():
    from fleetix.fleet import program_of

    home = "/home/planner/agent"
    assert program_of(["bash", home], home) == "custom"
    assert program_of(["/usr/bin/bash", "-e", home], home) == "custom"
    assert program_of(["/opt/runner/bin/runner", "--wait"], home) == "runner"
    assert program_of(["python3", "/opt/x/agent.py"], home) == "agent.py"
