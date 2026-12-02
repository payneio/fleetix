"""Who may reach into a principal's home, and who may not.

The uid boundary's whole claim is that no principal can read another's home. An
operator — or an agent managing the fleet — has to reach in anyway, or every
operation needs sudo. These are the two halves of that: the grant exists, and it
did not quietly become a way for principals to read each other.
"""

from pathlib import Path

from fleetix import doctor, sysops
from fleetix.config import Config
from fleetix.provision import own_group
from fleetix.registry import Principal, Registry


def test_a_principal_group_is_its_own():
    """Set-gid on the home makes files an operator writes inherit this group, so
    the principal can use them without anyone being able to chown."""
    assert own_group("sentry") == "p-sentry"
    assert own_group("sentry") != Config().group
    assert own_group("sentry") != Config().ops_group


def test_acl_groups_reads_named_entries(monkeypatch):
    out = (
        "user::rwx\n"
        "group::rwx\n"
        "group:fleet-ops:rwx\n"
        "mask::rwx\n"
        "other::---\n"
    )
    monkeypatch.setattr(sysops, "run",
                        lambda *a, **k: sysops.Result(0, out, ""))
    assert sysops.acl_groups(Path("/home/sentry")) == {"fleet-ops": "rwx"}


def test_an_entry_the_mask_nullifies_grants_nothing(monkeypatch):
    """A directory made 0700 inside a home with a default ACL carries the entry
    and grants nothing: the mask comes from the mode's group bits. `.docket` is
    exactly this, and reporting the entry would call it a leak."""
    out = (
        "user::rwx\n"
        "group::---\n"
        "group:fleet-ops:rwx\n"
        "mask::---\n"
        "other::---\n"
    )
    monkeypatch.setattr(sysops, "run", lambda *a, **k: sysops.Result(0, out, ""))
    assert sysops.acl_groups(Path("/home/sentry/.docket")) == {}


def test_a_partial_mask_reduces_rather_than_removes(monkeypatch):
    out = (
        "user::rwx\n"
        "group:fleet-ops:rwx\n"
        "mask::r-x\n"
        "other::---\n"
    )
    monkeypatch.setattr(sysops, "run", lambda *a, **k: sysops.Result(0, out, ""))
    assert sysops.acl_groups(Path("/home/sentry/.config")) == {"fleet-ops": "rx"}


def test_group_members_excludes_nobody_when_empty(monkeypatch):
    monkeypatch.setattr(sysops, "run",
                        lambda *a, **k: sysops.Result(0, "fleet-ops:x:40010:\n", ""))
    assert sysops.group_members("fleet-ops") == []


def test_group_members_reads_the_member_list(monkeypatch):
    monkeypatch.setattr(sysops, "run",
                        lambda *a, **k: sysops.Result(0, "fleet-ops:x:40010:payne,hr\n", ""))
    assert sysops.group_members("fleet-ops") == ["payne", "hr"]


class _Reg(Registry):
    def __init__(self, names):
        self._names = names

    def principals(self, include_retired: bool = True):
        return [Principal(name=n, uid=40000 + i) for i, n in enumerate(self._names)]


def test_a_principal_declared_as_an_operator_is_allowed(monkeypatch):
    """An HR agent has to be one. The point of the list is that allowing it is a
    decision somebody wrote down, not something that happened."""
    monkeypatch.setattr(sysops, "group_exists", lambda g: True)
    monkeypatch.setattr(sysops, "group_members", lambda g: ["payne", "hr"])
    checks = doctor._ops_group(Config(ops_principals=["hr"]), _Reg(["hr", "coder"]))
    assert checks[0].state == doctor.OK
    assert "hr" in checks[0].detail


def test_an_undeclared_principal_in_the_group_still_fails(monkeypatch):
    """Declaring one does not open the door for the rest."""
    monkeypatch.setattr(sysops, "group_exists", lambda g: True)
    monkeypatch.setattr(sysops, "group_members", lambda g: ["payne", "hr", "coder"])
    checks = doctor._ops_group(Config(ops_principals=["hr"]), _Reg(["hr", "coder"]))
    assert checks[0].state == doctor.FAIL
    assert "coder" in checks[0].detail and "hr" not in checks[0].detail


def test_a_principal_in_the_operator_group_is_a_failure(monkeypatch):
    """The one way the isolation dies quietly: a principal joins the group that
    holds an ACL on every home, and nothing else about the fleet looks different."""
    monkeypatch.setattr(sysops, "group_exists", lambda g: True)
    monkeypatch.setattr(sysops, "group_members", lambda g: ["payne", "coder"])
    checks = doctor._ops_group(Config(), _Reg(["coder", "planner"]))
    assert checks[0].state == doctor.FAIL
    assert "coder" in checks[0].detail


def test_operators_who_are_not_principals_pass(monkeypatch):
    monkeypatch.setattr(sysops, "group_exists", lambda g: True)
    monkeypatch.setattr(sysops, "group_members", lambda g: ["payne", "hr"])
    checks = doctor._ops_group(Config(), _Reg(["coder", "planner"]))
    assert checks[0].state == doctor.OK


def test_a_missing_operator_group_warns_rather_than_fails(monkeypatch):
    """Not an error — a fleet nobody has set up for operation still works, it just
    needs sudo for everything."""
    monkeypatch.setattr(sysops, "group_exists", lambda g: False)
    checks = doctor._ops_group(Config(), _Reg([]))
    assert checks[0].state == doctor.WARN


def _declared(tmp_path, files):
    root = tmp_path / "sentry"
    (root / "home").mkdir(parents=True)
    (root / "principal.toml").write_text('description = "Watches CI"\n')
    for path in files:
        target = root / "home" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n")
    return Config(declared_dir=tmp_path)


def test_a_declared_file_the_principal_cannot_read_fails(tmp_path, monkeypatch):
    """lead-engineer's env file kept the operator group from before set-gid, and
    an apply never rewrote it because its content already matched."""
    config = _declared(tmp_path, ["agent", ".config/agent/env"])
    monkeypatch.setattr(sysops, "stat_privileged", lambda p: ("660", "payne", "fleet-ops"))
    monkeypatch.setattr(sysops, "is_readable_by",
                        lambda name, path: not path.endswith(".config/agent/env"))
    check = doctor._declared_readable(config, "sentry", Path("/home/sentry"))
    assert check.state == doctor.FAIL
    assert ".config/agent/env" in check.detail and "agent," not in check.detail


def test_a_declared_file_not_yet_applied_is_not_this_checks_business(tmp_path, monkeypatch):
    config = _declared(tmp_path, ["agent"])
    monkeypatch.setattr(sysops, "stat_privileged", lambda p: None)
    monkeypatch.setattr(sysops, "is_readable_by", lambda name, path: False)
    assert doctor._declared_readable(config, "sentry", Path("/home/sentry")).state == doctor.OK


def test_an_undeclared_principal_is_skipped(tmp_path):
    assert doctor._declared_readable(Config(declared_dir=tmp_path), "sentry",
                                     Path("/home/sentry")) is None


def test_access_asks_the_shell_not_coreutils(monkeypatch):
    """uutils' /usr/bin/test ignores supplementary groups and ACLs, which is the
    only way a principal reaches what an operator writes into its home."""
    seen = []
    monkeypatch.setattr(sysops, "run",
                        lambda *a, **k: seen.append(a) or sysops.Result(0, "", ""))
    assert sysops.is_readable_by("sentry", "/home/sentry/agent")
    argv = seen[0]
    assert argv[:4] == ("sudo", "-u", "sentry", "/bin/sh")
    assert "test" not in argv[:4] and argv[-1] == "/home/sentry/agent"
