"""The uid policy, as tests rather than as a paragraph.

`docs/uid-policy.md` says a uid is held from allocation until a verified purge,
reused only after a quarantine, and that rows are never deleted — so who held a
uid on any day can always be answered. That is the whole audit argument, so it is
tested here, not trusted.
"""

from datetime import date

import pytest

from fleetix import registry as registry_mod
from fleetix.registry import PolicyError, Registry

SEED = """\
# a comment that must survive a write
next_uid: 40001
group: fleet # gid 40000

principals: []
"""


@pytest.fixture
def blank(tmp_path, monkeypatch):
    monkeypatch.setattr(registry_mod.sysops, "name_of", lambda uid: None)
    path = tmp_path / "principals.yaml"
    path.write_text(SEED)
    return Registry.load(path)


def test_allocate_takes_next_uid_and_bumps_it(blank):
    uid = blank.allocate("researcher", principal_id="abc", agent="reference.sh")
    assert uid == 40001
    assert blank.next_uid == 40002
    assert blank.get("researcher").uid == 40001
    assert blank.get("researcher").active


def test_allocation_is_written_in_the_same_operation(blank):
    blank.allocate("researcher")
    reloaded = Registry.load(blank.path)
    assert reloaded.next_uid == 40002
    assert reloaded.get("researcher").uid == 40001


def test_comments_survive_a_write(blank):
    blank.allocate("researcher")
    assert "a comment that must survive a write" in blank.path.read_text()
    assert "gid 40000" in blank.path.read_text()


def test_a_name_is_allocated_once(blank):
    blank.allocate("researcher")
    with pytest.raises(PolicyError, match="already in the registry"):
        blank.allocate("researcher")


def test_a_uid_held_by_a_row_is_never_handed_out_again(blank):
    blank.allocate("researcher")
    blank.retire("researcher")
    blank.data["next_uid"] = 40001  # somebody edits the file backwards
    with pytest.raises(PolicyError, match="held by an unpurged row"):
        blank.allocate("successor")


def test_a_uid_that_exists_on_the_machine_is_refused(blank, monkeypatch):
    """An account can outlive the row that described it. Re-adopting its number
    is exactly what the policy forbids."""
    monkeypatch.setattr(registry_mod.sysops, "name_of",
                        lambda uid: "someone-else" if uid == 40001 else None)
    with pytest.raises(PolicyError, match="already exists on this machine"):
        blank.allocate("researcher")


def test_allocation_outside_the_range_is_refused(blank):
    blank.data["next_uid"] = 41000
    with pytest.raises(PolicyError, match="outside the fleetix range"):
        blank.allocate("researcher")


def test_retirement_keeps_the_row_and_the_uid(blank):
    blank.allocate("researcher")
    retired = blank.retire("researcher", when=date(2026, 8, 21))
    assert retired.valid_to == "2026-08-21"
    assert retired.uid == 40001
    assert retired.active is False
    assert blank.get("researcher") is not None       # the row is never deleted
    assert blank.next_uid == 40002                   # and the uid is not freed


def test_retiring_twice_is_refused(blank):
    blank.allocate("researcher")
    blank.retire("researcher")
    with pytest.raises(PolicyError, match="already retired"):
        blank.retire("researcher")


def test_a_uid_cannot_be_amended(blank):
    blank.allocate("researcher")
    with pytest.raises(PolicyError, match="not amendable"):
        blank.update("researcher", uid=40009)


def test_a_new_principal_is_recorded_as_unarmed(blank):
    """Provisioning produces an account, not a working agent. The row should not
    imply otherwise."""
    blank.allocate("researcher")
    assert blank.get("researcher").agent == "unarmed"
    blank.update("researcher", agent="runner")
    assert Registry.load(blank.path).get("researcher").agent == "runner"


def test_credentials_are_names_not_values(blank):
    blank.allocate("researcher", credentials=["AGENT_RESEARCHER_TOKEN"])
    assert blank.get("researcher").credentials == ("AGENT_RESEARCHER_TOKEN",)


def test_a_written_row_matches_the_hand_written_ones(blank):
    """The registry is a file people read. A row should not advertise whether a
    program or a person wrote it."""
    blank.allocate("researcher", principal_id="abc",
                   credentials=["AGENT_RESEARCHER_TOKEN"], when=date(2026, 8, 21))
    text = blank.path.read_text()
    assert "valid_from: 2026-08-21" in text          # a date, not a quoted string
    assert "valid_to: null" in text                  # a decision, not a blank
    assert "credentials: [AGENT_RESEARCHER_TOKEN]" in text   # inline, like the rest
    assert "  - name: researcher" in text            # the file's own indentation


def test_description_round_trips_and_is_optional(blank):
    """`ls` answers "what is this?" only if the registry carries a description.

    Without one the roster says three principals are alive and nothing about why
    they exist — which is how a fleet ends up with two agents nobody can account
    for. `notes` is the longer story; this is the line that fits in a column.
    """
    blank.allocate("watcher", description="Watches CI and raises what broke")
    reloaded = Registry.load(blank.path)
    assert reloaded.get("watcher").description == "Watches CI and raises what broke"

    blank.allocate("quiet")
    assert Registry.load(blank.path).get("quiet").description is None
    # An absent description writes no key, so a hand-maintained file stays clean.
    assert "description:" not in blank.path.read_text().split("quiet")[1]


def test_a_rename_keeps_the_uid_and_the_row(blank):
    """The uid is bound to the identity, not the label. Renaming must not spend a
    new one: `journalctl _UID=` has to keep meaning the same actor, and retiring
    and re-provisioning would split one actor across two numbers — the exact
    mis-attribution docs/uid-policy.md exists to prevent."""
    uid = blank.allocate("planner", principal_id="abc", description="plans things")
    renamed = blank.rename("planner", "life-planner")
    assert renamed.uid == uid
    assert renamed.principal_id == "abc"
    assert renamed.description == "plans things"
    assert blank.get("planner") is None
    assert Registry.load(blank.path).get("life-planner").uid == uid
    # and the uid was not handed out again
    assert blank.next_uid == uid + 1


def test_a_name_is_not_reused_either(blank):
    """A retired row still owns its uid in the journal; two rows answering to one
    name makes that unreadable."""
    blank.allocate("planner")
    blank.retire("planner")
    blank.allocate("coder")
    with pytest.raises(PolicyError, match="reused only after"):
        blank.rename("coder", "planner")


def test_renaming_onto_a_live_name_is_refused(blank):
    blank.allocate("planner")
    blank.allocate("coder")
    with pytest.raises(PolicyError):
        blank.rename("coder", "planner")


# ------------------------------------------------------------- purge and reuse


def test_a_retired_uid_is_not_free_until_purged(blank):
    blank.allocate("researcher")
    blank.retire("researcher")
    assert blank.free_uids(quarantine_days=0) == []
    assert blank.allocate("coder") == 40002


def test_purging_needs_retirement_first(blank):
    blank.allocate("researcher")
    with pytest.raises(PolicyError, match="not retired"):
        blank.purge("researcher")


def test_a_purged_uid_waits_out_the_quarantine(blank):
    blank.allocate("researcher", when=date(2026, 1, 1))
    blank.retire("researcher", when=date(2026, 1, 2))
    blank.purge("researcher", when=date(2026, 1, 3))
    assert blank.free_uids(30, today=date(2026, 1, 20)) == []
    assert blank.free_uids(30, today=date(2026, 2, 2)) == [40001]
    assert blank.allocate("coder", quarantine_days=30, when=date(2026, 2, 2)) == 40001
    assert blank.next_uid == 40002          # the high-water mark does not move back


def test_a_scratch_uid_is_free_at_once(blank):
    blank.allocate("probe", scratch=True, when=date(2026, 1, 1))
    blank.retire("probe", when=date(2026, 1, 1))
    blank.purge("probe", when=date(2026, 1, 1))
    assert blank.candidate(today=date(2026, 1, 1)) == 40001


def test_the_lowest_free_uid_is_taken_first(blank):
    for name in ("a", "b", "c"):
        blank.allocate(name, scratch=True)
    for name in ("c", "a"):
        blank.retire(name)
        blank.purge(name)
    assert blank.free_uids() == [40001, 40003]
    assert blank.allocate("d") == 40001


def test_who_held_a_uid_is_answered_by_date(blank):
    blank.allocate("probe", scratch=True, when=date(2026, 1, 1))
    blank.retire("probe", when=date(2026, 1, 5))
    blank.purge("probe", when=date(2026, 1, 5))
    blank.allocate("finance", when=date(2026, 1, 6))
    assert [p.name for p in blank.holders(40001)] == ["probe", "finance"]
    assert blank.holder_at(40001, date(2026, 1, 3)).name == "probe"
    assert blank.holder_at(40001, date(2026, 1, 9)).name == "finance"
    assert blank.get("finance").uid == 40001


def test_a_purged_name_can_be_given_again(blank):
    blank.allocate("finance", scratch=True)
    blank.retire("finance")
    blank.purge("finance")
    blank.allocate("finance")
    assert blank.get("finance").active
    assert len(blank.holders(40001)) == 2


def test_record_refuses_a_held_uid(blank):
    blank.allocate("researcher")
    with pytest.raises(PolicyError, match="held"):
        blank.record("other", 40001)


def test_a_failed_provision_records_nothing(blank):
    """candidate() only names a uid; nothing is written until record()."""
    uid = blank.candidate()
    assert Registry.load(blank.path).allocated_uids() == set()
    assert blank.candidate() == uid
