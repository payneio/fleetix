"""The join, and the two places it is easy to get subtly wrong."""

from datetime import datetime, timedelta, timezone

from fleetix.docket import Docket
from fleetix.fleet import Status, since
from fleetix.registry import Principal

PLANNER = "wild-life:person:0fe51100"
CODER = "wild-life:person:04397027"


def _entry(delegate, state):
    return {"delegate": delegate, "state": state, "your_role": None}


def test_the_inbox_is_read_from_delegate_not_from_your_role():
    """`your_role` is computed against whoever asked, and the operator is not a
    party to its agents' entries — so it says nothing about the principal."""
    entries = [_entry(PLANNER, "offered"), _entry(CODER, "accepted")]
    assert Docket.inbox(entries, PLANNER) == [entries[0]]
    assert Docket.counts(entries, PLANNER) == (1, 0)
    assert Docket.counts(entries, CODER) == (0, 1)


def test_an_unreachable_register_counts_nothing_rather_than_guessing():
    assert Docket.counts(None, PLANNER) == (0, 0)
    assert Docket.inbox(None, PLANNER) == []


def _status(**values):
    person = Principal(name="planner", uid=40002, valid_to=values.pop("valid_to", None))
    return Status(principal=person, **values)


def test_health_reads_the_machine_not_the_registry():
    assert _status(account="planner", timer_state="active", last_result="success").health == "ok"
    assert _status(account="planner", timer_state="inactive").health == "paused"
    assert _status(account="planner", timer_state="active",
                   last_result="exit-code").health == "failed"
    assert _status(account=None).health == "missing"


def test_a_retired_principal_is_not_a_fault():
    """Its account is gone and its timer is off. That is retirement working."""
    assert _status(account=None, valid_to="2026-08-21").health == "retired"


def test_since_says_something_at_every_scale():
    now = datetime.now(tz=timezone.utc)
    assert since(None) == "—"
    assert since(now - timedelta(seconds=9)).endswith("s ago")
    assert since(now - timedelta(minutes=9)).endswith("m ago")
    assert since(now - timedelta(hours=9)).endswith("h ago")
    assert since(now - timedelta(days=9)).endswith("d ago")


def test_a_unit_that_failed_stays_failed_while_it_retries():
    """systemd resets `Result` to success the moment a unit starts activating.
    A check that happened to run during a tick would call a principal that fails
    every single time perfectly healthy."""
    mid_tick = _status(account="planner", timer_state="active",
                       service_state="failed", last_result="success")
    assert mid_tick.health == "failed"
