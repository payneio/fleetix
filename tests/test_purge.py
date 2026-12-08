"""What purge looks for, and the subordinate id blocks provisioning hands out."""

from pathlib import Path

from fleetix import subids
from fleetix.config import Config
from fleetix.provision import Ids, Leftover, acl_entries, find_args

CFG = Config()


def test_a_block_is_derived_from_the_uid_and_sits_above_incus():
    first = subids.block_for(CFG, 40000)
    later = subids.block_for(CFG, 40012)
    assert first.start == 1_001_000_000
    assert later.start == 1_001_000_000 + 12 * 65536
    incus = subids.Block("root", 1_000_000, 1_000_000_000)
    assert not subids.block_for(CFG, CFG.uid_max).overlaps(incus)
    assert not first.overlaps(subids.block_for(CFG, 40001))


def test_conflicts_ignore_the_owner_itself():
    block = subids.block_for(CFG, 40012, "finance")
    existing = subids.parse(f"finance:{block.start}:65536\nother:{block.end}:10\n")
    assert [b.owner for b in subids.conflicts(block, existing)] == ["other"]


def test_useradd_is_told_the_exact_block():
    args = subids.useradd_args(subids.Block("x", 100, 10))
    assert "SUB_UID_MIN=100" in args and "SUB_UID_MAX=109" in args
    assert "SUB_GID_COUNT=10" in args


def test_removing_an_owner_keeps_everyone_else():
    text = "a:1:2\nb:3:4\nbb:5:6\n"
    assert subids.without(text, "b") == "a:1:2\nbb:5:6\n"


def test_the_uid_is_not_matched_as_a_group():
    """p-test2 is gid 40009, test's uid: matching uid numbers as groups would have
    called test2's files test's leftovers."""
    args = find_args(CFG, "/", Ids(uid=40009, gid=40008, blocks=[]))
    joined = " ".join(args)
    assert "-uid 40009" in joined and "-gid 40008" in joined
    assert "-gid 40009" not in joined


def test_a_block_is_matched_as_a_range():
    joined = " ".join(find_args(CFG, "/", Ids(uid=1, gid=None, blocks=[(100, 199)])))
    assert "-uid +99 -uid -200" in joined and "-gid +99 -gid -200" in joined


def test_scans_skip_what_no_principal_can_write():
    args = find_args(CFG, "/", Ids(uid=1, gid=None, blocks=[]))
    assert "/home/payne" in args and "/var/lib/incus" in args and "-prune" in args


GETFACL = """\
# file: /data/shared
# owner: payne
# group: payne
user::rwx
user:40012:rwx
group::r-x
group:40001:rwx
mask::rwx
other::---
default:user:40012:r-x
default:group:40020:r-x

# file: /data/other
user::rw-
group:40020:rw-
"""


def test_acl_entries_name_only_its_ids():
    found = acl_entries(GETFACL, Ids(uid=40012, gid=40020, blocks=[]))
    assert found[Path("/data/shared")] == (
        "user:40012:rwx", "default:user:40012:r-x", "default:group:40020:r-x")
    assert found[Path("/data/other")] == ("group:40020:rw-",)


def test_acl_removals_match_setfacl():
    leftover = Leftover(Path("/x"), acl=("user:40012:rwx", "default:group:40020:r-x"))
    assert leftover.acl_removals() == ["-x", "user:40012", "-x", "default:group:40020"]


def test_scratch_space_is_recognised():
    assert Leftover(Path("/tmp/a/b")).in_any(["/tmp"])
    assert not Leftover(Path("/tmpfoo")).in_any(["/tmp"])


def test_a_system_id_inside_a_block_is_not_the_principals():
    """useradd's old blocks covered snap_daemon (584788): its CUPS files are not
    a leftover of the principal that happened to hold that block."""
    from fleetix.provision import owned_by
    ids = Ids(uid=40009, gid=40008, blocks=[(558752, 624287)])
    assert owned_by(ids, 0, 584788, set(), {584788}) == ""
    assert owned_by(ids, 0, 584790, set(), {584788}) == "gid 584790, in its block"
    assert owned_by(ids, 40009, 0, set(), set()) == "uid 40009"
    assert owned_by(ids, 0, 40008, set(), {40008}) == "gid 40008"


def test_its_home_can_be_skipped():
    args = find_args(CFG, "/", Ids(uid=1, gid=None, blocks=[]), skip=["/home/x"])
    assert "/home/x" in args


def test_a_rename_carries_the_block():
    assert subids.renamed("planner:1:2\nplanner2:3:4\n", "planner", "life-planner") == \
        "life-planner:1:2\nplanner2:3:4\n"
