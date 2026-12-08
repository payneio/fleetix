# uid allocation

**A uid is held from the day it is allocated until a purge has verified that
nothing on the machine still carries it. Then, after a quarantine, it can be given
out again. Rows are never deleted, so who held a uid on any day can always be
answered.**

## Why

The audit argument for real accounts rests on `journalctl _UID=`, file ownership,
and process accounting. All three record a **number**.

The rule used to be *never reuse a uid*, because a recycled number silently
re-attributes everything the last holder left: files in shared paths, ACL entries
granting it access, journal lines. Wrong provenance is worse than none — it looks
like an answer. But never reusing runs out (the range is 1,000 numbers), and on
2026-12-08 one hire spent eight of them on test principals in eleven minutes.

So reuse is allowed, on two conditions that answer the reason it was forbidden:

1. **Nothing carries the number any more.** `fleetix purge` removes the account,
   home, crontab, the principal's own group, its subordinate id blocks, its
   fleetix state, and ACL entries naming any of its ids; it rotates the journal so
   the next holder starts a new file. Then it searches the disks for files owned
   by its uid, its group or an id in its blocks. Those in scratch space are
   deleted; anywhere else they stop the purge, unchanged, until the operator says
   to delete or re-own them (`--delete-leftovers`, `--chown-leftovers`). Only when
   a re-check finds nothing is the row marked `purged`.
2. **History stays readable.** The row is kept with `valid_from`, `valid_to` and
   `purged`, so a journal line or a file is attributed by (uid, date):
   `fleetix who 40012 --at 2026-12-08`. `fleetix logs` and `show` read the journal
   from the current holder's `valid_from` only.

A purged uid waits `quarantine_days` (30) before it is handed out, so anyone
reading fresh history isn't handed a number that just changed hands. A principal
provisioned with `--scratch` — a throwaway, for trying something — is purged when
it is retired and its uid is free at once.

**Homes are disposable. The identifier is held until it provably is too.**

## The range

| range | holder | note |
|---|---|---|
| 1000 | payne | the human |
| 30001–30032 | `nixbld1..32` | Nix build users |
| **40000–40999** | **fleetix principals** | 40000 is the `fleet` gid |
| 61184–65519 | systemd `DynamicUser` | transient; **no name→uid stability guarantee** |

The fleetix range sits clear of both. Nothing dynamic may ever be allocated into
it, precisely because `DynamicUser` recycles without checking anything.

## The rule

1. `registry.candidate()` names the uid: the lowest purged uid past quarantine,
   else `next_uid`. It refuses one any unpurged row holds and one `passwd`
   already knows (an account can outlive its row).
2. `useradd` runs. **Only if it succeeds** does `registry.record()` write the row
   and, if it used `next_uid`, raise it. A failed provision spends nothing.
   `next_uid` is a high-water mark and is never lowered.
3. Retiring sets `valid_to`; the uid stays held. Purging sets `purged`.

`fleetix doctor` re-checks it: every account in the range is held by an unpurged
row, every held row's account exists, and no two unpurged rows share a uid.

## Subordinate ids

Each principal gets a block of 65,536 subordinate uids and gids (`/etc/subuid`,
`/etc/subgid`) for rootless containers. Fleetix chooses it rather than leaving it
to `useradd`, whose window in `/etc/login.defs` (100,000–600,100,000) lay mostly
under incus's root range at 1,000,000 and ran out after 13 principals — and also
contained system ids (snapd's `snap_daemon` is 584788).

A block is derived from the uid: `subid_base + (uid - uid_min) * subid_count`,
with `subid_base` 1,001,000,000, just above incus. Two principals can't collide,
the block comes back with the uid (safe only because the purge searched for every
id in it), and the 1,000 possible blocks end below 1.07 billion. Principals made
before this keep the blocks they have; `doctor` warns when one contains a real
account's or group's number.

## Where the registry lives

`/var/lib/fleetix/principals.yaml`, root-owned, `0644`.

Machine state, not a dotfile — deliberately. The audit argument is about *this
box*: `journalctl _UID=`, file ownership and process accounting all record a
number that means one thing here regardless of which operator account is asking.
A registry under one operator's `$HOME` would be invisible to the next one, and
two operators each holding their own idea of `next_uid` is precisely how a uid
gets reused.

Reads are unprivileged. Writes go through `sudo`, like every other privileged
step in provisioning.

A principal is `(principal_id, uid, valid_from, valid_to)`. `principal_id` is the
identity — stable, portable, and the thing a credential attests to. **`uid` is one
*binding* of that identity**, valid on this machine for that interval.

That distinction is not pedantry: a uid does not survive the network. Keep the
principal id primary and running an agent off-box later is a new binding, not a
redesign. Invert it — treat the uid as the identity — and you have built something
that only works on one machine.
