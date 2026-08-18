# uid allocation

**uids are allocated monotonically from 40000–40999 and are never reused.**

## Why

The audit argument for real accounts rests on `journalctl _UID=`, file ownership,
and process accounting. All three record a **number**.

If a principal is deleted and its uid is later recycled, every historical journal
entry and every surviving file silently re-attributes to whoever holds that number
now. The registry then joins *wrongly* rather than not at all, and wrong
provenance is worse than absent provenance — it looks like an answer.

`userdel -r` removes the home. It does not remove what the agent wrote to shared
paths, a git object store, `/tmp` or `/run`. Those keep a numeric owner with no
passwd entry and are re-adopted on the next allocation.

**Homes are disposable. The identifier is not.**

## The range

| range | holder | note |
|---|---|---|
| 1000 | payne | the human |
| 30001–30032 | `nixbld1..32` | Nix build users |
| **40000–40999** | **fleetix principals** | 40000 is the `fleet` gid |
| 61184–65519 | systemd `DynamicUser` | transient; **no name→uid stability guarantee** |

The fleetix range sits clear of both. Nothing dynamic may ever be allocated into
it, precisely because `DynamicUser` recycles and this range must not.

## The rule

1. Take `next_uid` from `principals.yaml`.
2. Increment it. Never decrement it.
3. On retirement set `valid_to` and **keep the row forever**. Never clear `uid`.

A principal is `(principal_id, uid, valid_from, valid_to)`. `principal_id` is the
identity — stable, portable, and the thing a credential attests to. **`uid` is one
*binding* of that identity**, valid on this machine for that interval.

That distinction is not pedantry: a uid does not survive the network. Keep the
principal id primary and running an agent off-box later is a new binding, not a
redesign. Invert it — treat the uid as the identity — and you have built something
that only works on one machine.
