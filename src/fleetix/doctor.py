"""Checks for the things that have actually gone wrong here.

Not a generic health check. Every item below is either a property the design
claims (isolation, modes, one binding per uid) or an incident that has already
happened on this box once — a retired job re-armed by a declarative apply, a home
whose `.config` its own principal could not write, an agent that stopped working
and told only `journalctl`.

A check reports what is; it never repairs. Repair is a decision.
"""

from __future__ import annotations

import grp
import pwd
from dataclasses import dataclass
from pathlib import Path

from fleetix import declare, fleet, subids, sysops
from fleetix.config import Config
from fleetix import provision
from fleetix.provision import (
    EXIT_RECORD, FORBIDDEN, NO_RESTART_STATUS, UNIT,
)
from fleetix.registry import Registry

OK, WARN, FAIL = "ok", "warn", "fail"

#: A unit that has restarted more than this since it last settled is looping
#: rather than running. Not fatal — `Restart=always` is doing its job — but it is
#: the shape of an agent that cannot start and nobody noticed.
RESTART_ALARM = 20


@dataclass
class Check:
    name: str
    state: str
    detail: str = ""

    @property
    def bad(self) -> bool:
        return self.state != OK


def _duplicate_runners(config: Config) -> Check:
    """Two runners polling one inbox is the incident in the README.

    A `wildpc disable` is undone by the next `apply`, because the manifest is the
    truth and it was still on disk. The old runner then ran a model every 60
    seconds against an endpoint that had been retired.
    """
    jobs = sorted(Path.home().glob(".wildpc/deployments/jobs/agent-*.yaml"))
    units = sysops.run("systemctl", "--user", "list-unit-files", "wildpc-agent-*")
    armed = [
        line.split()[0]
        for line in units.out.splitlines()
        if line.startswith("wildpc-agent-") and "enabled" in line
    ]
    if jobs or armed:
        found = [str(j) for j in jobs] + armed
        return Check(
            "duplicate runners", FAIL,
            "retire the manifest, not just the unit: " + ", ".join(found),
        )
    return Check("duplicate runners", OK, "no Wild PC agent job manifests or timers")


def _shared_dir(config: Config) -> list[Check]:
    """The one thing fleetix guarantees about the shared place: who may write it.

    It exists because a 0700 home is unreachable from another uid. Root owns it
    so that nothing one principal can edit is something another principal runs.
    What is *in* it is not fleetix's business and is not checked.
    """
    stat = sysops.stat_privileged(config.shared_dir)
    if stat is None:
        return [Check("shared dir", WARN, f"{config.shared_dir} does not exist")]
    mode, owner, group = stat
    if (mode, owner, group) != ("755", "root", config.group):
        return [Check(
            "shared dir", FAIL,
            f"{config.shared_dir} is {mode} {owner}:{group}, wanted 755 root:{config.group} "
            "— a principal that can write it can change what another principal runs",
        )]
    return [Check("shared dir", OK, f"{config.shared_dir} is 755 root:{config.group}")]


def _ops_group(config: Config, registry: Registry) -> list[Check]:
    """No principal may be an operator.

    Operators reach every home by ACL. A principal that joined that group could
    read every other principal's home, which is the one property the uid boundary
    exists to provide — and it would do so silently, because nothing else about
    the fleet would look different.
    """
    if not sysops.group_exists(config.ops_group):
        return [Check("operators", WARN,
                      f"no {config.ops_group} group — every operation needs sudo")]
    members = set(sysops.group_members(config.ops_group))
    principals = {p.name for p in registry.principals(include_retired=False)}
    allowed = set(config.ops_principals)
    unexpected = sorted((members & principals) - allowed)
    declared = sorted(members & principals & allowed)
    if unexpected:
        return [Check("operators", FAIL,
                      f"{', '.join(unexpected)} are principals in {config.ops_group} "
                      "and not in ops_principals — each can read every other "
                      "principal's home")]
    detail = f"{config.ops_group}: {len(members)} member(s)"
    detail += (f"; {', '.join(declared)} declared as operator principal(s)"
               if declared else ", no principal among them")
    return [Check("operators", OK, detail)]


def _fleetixd(config: Config) -> list[Check]:
    """The socket, and who it is open to.

    This is the whole unprivileged path: if its mode or group is wrong the fleet
    is either unoperable without sudo, or operable by anyone. systemd sets both
    from the unit, so a wrong answer here means the unit on disk is not the one
    fleetix ships.
    """
    path = Path("/run/fleetix/fleetixd.sock")
    stat = sysops.stat_privileged(path)
    if stat is None:
        return [Check("fleetixd", WARN,
                      f"{path} is not there — every privileged operation needs sudo, "
                      "and an agent cannot use sudo at all")]
    mode, owner, group = stat
    if group != config.ops_group or mode not in ("660", "0660"):
        return [Check("fleetixd", FAIL,
                      f"{path} is {mode} {owner}:{group}, wanted 0660 root:"
                      f"{config.ops_group}")]
    checks = [Check("fleetixd", OK, f"{path} 0660 root:{config.ops_group}")]

    # The unit runs this as root. If anyone else can write it, that is root for
    # them — which would quietly undo the point of the group being the authority.
    binary = None
    unit = Path("/etc/systemd/system/fleetixd@.service")
    if unit.is_file():
        for line in unit.read_text().splitlines():
            if line.startswith("ExecStart="):
                binary = Path(line.split("=", 1)[1].split()[0])
    if binary is not None:
        stat = sysops.stat_privileged(binary)
        if stat is None:
            checks.append(Check("fleetixd: binary", FAIL, f"{binary} is not there"))
        else:
            mode, owner, _ = stat
            writable_by_other = owner != "root" or mode[-2] in "2367" or mode[-1] in "2367"
            checks.append(
                Check("fleetixd: binary", WARN,
                      f"{binary} is {mode} {owner} — root runs it, so whoever can "
                      "write it can be root. Install it root-owned.")
                if writable_by_other else
                Check("fleetixd: binary", OK, f"{binary} {mode} {owner}")
            )
    return checks


def _registry_vs_machine(config: Config, registry: Registry) -> list[Check]:
    checks = []
    accounts = sysops.accounts_in_range(config.uid_min, config.uid_max)
    # A reused uid has several rows; the one that matters is the unpurged one.
    rows = {person.uid: person for person in registry.principals() if not person.purged}

    missing = [
        f"{p.name} ({p.uid})" for p in registry.principals(include_retired=False)
        if p.uid not in accounts
    ]
    checks.append(
        Check("accounts", FAIL, "in the registry but not on the machine: " + ", ".join(missing))
        if missing else Check("accounts", OK, f"{len(rows)} held uids, all active ones present")
    )

    stray = [f"{name} ({uid})" for uid, name in accounts.items() if uid not in rows]
    checks.append(
        Check("unregistered accounts", FAIL,
              "in the fleetix range but held by no unpurged row: " + ", ".join(stray))
        if stray else Check("unregistered accounts", OK, "no uid in range is unaccounted for")
    )

    mismatched = [
        f"{p.name} is uid {p.uid} in the registry, {accounts[p.uid]!r} in passwd"
        for p in rows.values() if p.uid in accounts and accounts[p.uid] != p.name
    ]
    if mismatched:
        checks.append(Check("uid bindings", FAIL, "; ".join(mismatched)))

    highest = max(registry.allocated_uids(), default=config.uid_min - 1)
    checks.append(
        Check("next_uid", FAIL,
              f"next_uid {registry.next_uid} is not past the highest allocated uid {highest}")
        if registry.next_uid <= highest
        else Check("next_uid", OK, f"{registry.next_uid}, past every allocation; "
                   f"{len(registry.free_uids(config.quarantine_days))} purged uid(s) free")
    )
    checks += _subids(registry)
    checks += _orphan_groups(registry)
    return checks


def _subids(registry: Registry) -> list[Check]:
    """Every principal that has an account has a block in both files, and no two
    blocks in either file overlap — rootless containers map into them."""
    checks = []
    for path in (subids.SUBUID, subids.SUBGID):
        blocks = subids.read(path)
        owners = {b.owner for b in blocks}
        lacking = [p.name for p in registry.principals(include_retired=False)
                   if sysops.uid_of(p.name) is not None and p.name not in owners]
        overlaps = [f"{a.owner}/{b.owner}" for i, a in enumerate(blocks)
                    for b in blocks[i + 1:] if a.overlaps(b)]
        problems = ([f"no block: {', '.join(lacking)}"] if lacking else []) + (
            [f"overlapping: {', '.join(overlaps)}"] if overlaps else [])
        checks.append(
            Check(f"{path.name}", WARN if lacking and not overlaps else FAIL,
                  "; ".join(problems))
            if problems else Check(f"{path.name}", OK, f"{len(blocks)} blocks, none overlap")
        )
        # A block holding a real account's or group's number: that id can't be
        # mapped safely in a container, and its files read as the principal's.
        known = ({e.pw_uid: e.pw_name for e in pwd.getpwall()} if path == subids.SUBUID
                 else {g.gr_gid: g.gr_name for g in grp.getgrall()})
        principals = {p.name for p in registry.principals() if not p.purged}
        shadowed = [f"{b.owner} holds {known[i]} ({i})" for b in blocks
                    if b.owner in principals for i in known if b.start <= i <= b.end]
        if shadowed:
            checks.append(Check(f"{path.name} vs system ids", WARN, "; ".join(shadowed)))
    return checks


def _orphan_groups(registry: Registry) -> list[Check]:
    """A principal's own group outliving it (a purge removes it)."""
    live = {provision.own_group(p.name) for p in registry.principals() if not p.purged}
    orphans = [g for g in sysops.groups_named("p-") if g not in live]
    return [
        Check("principal groups", WARN, "no principal for: " + ", ".join(orphans))
        if orphans else Check("principal groups", OK, "each belongs to a principal")
    ]


def _principal(status: fleet.Status, config: Config) -> list[Check]:
    name = status.name
    checks = []
    if status.account is None:
        return [Check(f"{name}: account", FAIL, f"uid {status.uid} has no passwd entry")]

    exposed = [path for path in FORBIDDEN if sysops.is_readable_by(name, path)]
    checks.append(
        Check(f"{name}: isolation", FAIL, "READABLE: " + ", ".join(exposed))
        if exposed else Check(f"{name}: isolation", OK, "cannot read the operator's files")
    )

    home = Path(f"/home/{name}")
    wrong = []
    for path, mode, owner in (
        (home, "2770", name),
        (home / ".config/fleet/env", "600", name),
    ):
        stat = sysops.stat_privileged(path)
        if stat is None:
            wrong.append(f"{path} missing")
            continue
        actual_mode, actual_owner, _ = stat
        if actual_mode != mode or actual_owner != owner:
            wrong.append(f"{path} is {actual_mode} {actual_owner}, wanted {mode} {owner}")

    # `~/agent` is the exception: an operator may write it, so the owner may be
    # one. What has to hold is that the principal can run it and nobody outside
    # its own group can write it — ownership was only ever a proxy for that.
    stat = sysops.stat_privileged(home / "agent")
    if stat is None:
        wrong.append(f"{home}/agent missing")
    else:
        actual_mode, actual_owner, actual_group = stat
        bits = int(actual_mode[-3:], 8)
        if actual_owner != name and actual_group != provision.own_group(name):
            wrong.append(f"{home}/agent is {actual_owner}:{actual_group} — {name} "
                         "cannot be given it without a chown")
        elif not (bits & 0o100 or bits & 0o010):
            wrong.append(f"{home}/agent is {actual_mode} — its unit cannot exec it")
        elif bits & 0o002:
            wrong.append(f"{home}/agent is {actual_mode} — world-writable")
    checks.append(
        Check(f"{name}: modes", FAIL, "; ".join(wrong)) if wrong
        else Check(f"{name}: modes", OK, "home 2770, credential 0600, agent 0700, all its own")
    )

    # A principal has to carry its own group, or nothing an operator writes into
    # its home is usable: those files are owned by the operator and reachable only
    # through that group. Membership is set when a process starts and a user unit
    # inherits from its *manager*, so a principal provisioned before its group
    # existed keeps the old set through any number of `fleetix restart`s — and the
    # symptom is `status=203/EXEC` on a file that is plainly there.
    if status.running:
        pids = sysops.unit_pids(status.uid, UNIT) or []
        own = sysops.gid_of(provision.own_group(name))
        carried = sysops.process_groups(pids[0]) if pids else None
        if own is not None and carried is not None and own not in carried:
            checks.append(Check(
                f"{name}: own group", FAIL,
                f"its process lacks {provision.own_group(name)} ({own}), so it "
                f"cannot use anything an operator writes into its home. Run: "
                f"sudo systemctl restart user@{status.uid}.service",
            ))
        elif own is not None and carried is not None:
            checks.append(Check(f"{name}: own group", OK,
                                f"carries {provision.own_group(name)} ({own})"))

    # A principal declared as an operator has to actually carry that group. It
    # is set when a process starts, and a user unit inherits from its *user
    # manager* — so `usermod` followed by `fleetix restart` looks like it worked
    # and changes nothing. hr hit exactly this: it did the work, could not write,
    # and reported "lacks active fleet-ops group", which was true.
    if name in config.ops_principals and status.running:
        pids = sysops.unit_pids(status.uid, UNIT) or []
        wanted = sysops.gid_of(config.ops_group)
        carried = sysops.process_groups(pids[0]) if pids else None
        if wanted is not None and carried is not None and wanted not in carried:
            checks.append(Check(
                f"{name}: operator group", FAIL,
                f"declared an operator but its running process lacks {config.ops_group} "
                f"({wanted}) — group membership is set at start and a user unit "
                f"inherits from its manager. Run: sudo systemctl restart "
                f"user@{status.uid}.service",
            ))
        elif wanted is not None and carried is not None:
            checks.append(Check(f"{name}: operator group", OK,
                                f"carries {config.ops_group} ({wanted})"))

    # Who may reach into this home, and whether a credential is still its own.
    # The ACL is what lets an operator work without sudo; the 0600 modes are the
    # only thing keeping credentials out of that same reach, so they are checked
    # together — widening one without the other is the mistake worth catching.
    acls = sysops.acl_groups(home)
    if config.ops_group not in acls:
        checks.append(Check(
            f"{name}: operator access", WARN,
            f"{config.ops_group} has no ACL on {home} — operating it needs sudo",
        ))
    else:
        private = []
        for path in (home / ".config/fleet", home / ".docket"):
            if config.ops_group in sysops.acl_groups(path):
                private.append(str(path))
        checks.append(
            Check(f"{name}: operator access", FAIL,
                  f"{config.ops_group} can reach {', '.join(private)} — credentials "
                  "are meant to stay the principal's alone")
            if private else
            Check(f"{name}: operator access", OK,
                  f"{config.ops_group}:{acls[config.ops_group]} on the home; "
                  "credential dirs untouched")
        )

    # A runtime keeps its own config and cache under ~/.config. `install -d`
    # creates missing parents as root, so a principal could end up unable to
    # write its own — which nothing notices until the first time it is offered
    # work and its runtime tries to start. researcher was in exactly that state:
    # `EACCES: mkdir '/home/researcher/.config/opencode'`.
    if not sysops.is_writable_by(name, str(home / ".config")):
        checks.append(Check(
            f"{name}: own config", FAIL,
            f"{home}/.config is not writable by {name} — its runtime cannot create "
            "state of its own, and will fail the first time it is given work",
        ))
    else:
        checks.append(Check(f"{name}: own config", OK, "can create its own runtime state"))

    declared = _declared_readable(config, name, home)
    if declared is not None:
        checks.append(declared)

    # The registry records which credentials a principal was given. The env file
    # is what it actually holds. They drift, and the registry is what anyone
    # reads to answer "what can this agent reach".
    held = set(sysops.credential_names(name))
    recorded = {c.partition("=")[0] for c in status.principal.credentials}
    if held and held != recorded:
        extra = ", ".join(sorted(held - recorded)) or "none"
        missing = ", ".join(sorted(recorded - held)) or "none"
        checks.append(Check(
            f"{name}: credentials", WARN,
            f"the registry and its env file disagree — holds but unrecorded: {extra}; "
            f"recorded but absent: {missing}",
        ))
    else:
        checks.append(Check(f"{name}: credentials", OK,
                            f"{len(held)} credential(s), as recorded"))

    # The unit is fleetix's own file, unlike ~/agent — so unlike ~/agent, it is
    # fair to check that it still does what fleetix promises. Read from systemd
    # rather than from the file: what the manager loaded is the truth, and a
    # comment change is not drift.
    shape = sysops.systemd_show(name, UNIT, "Restart", "RestartPreventExitStatus",
                                "PrivateTmp", "WantedBy", "ExecStopPost")
    wrong = []
    if shape.get("Restart") != "always":
        wrong.append(f"Restart={shape.get('Restart')}, wanted always — it will not "
                     "come back after it stops")
    if str(NO_RESTART_STATUS) not in (shape.get("RestartPreventExitStatus") or ""):
        wrong.append(f"nothing prevents a restart on exit {NO_RESTART_STATUS}, so an "
                     "agent with nothing to run loops instead of stopping")
    if shape.get("PrivateTmp") not in (None, "", "no"):
        # Provably not isolating anything on this box, and it aborts Chrome's
        # SUID sandbox. Both were measured, not assumed.
        wrong.append("PrivateTmp is on — it isolates nothing under an unprivileged "
                     "user manager here and breaks a browser sandbox; the unit "
                     "predates that being known")
    if shape and EXIT_RECORD not in (shape.get("ExecStopPost") or ""):
        wrong.append("it leaves no record of why it stopped, so without sudo "
                     "`fleetix ls` cannot tell failed from stopped")
    if shape and "default.target" not in (shape.get("WantedBy") or ""):
        wrong.append(f"WantedBy={shape.get('WantedBy')}, wanted default.target — it "
                     "will not come up at boot")
    if wrong:
        checks.append(Check(f"{name}: unit shape", WARN,
                            "; ".join(wrong) + f" — `fleetix rewrite-unit {name}`"))

    if status.unit_enabled != "enabled" or not status.linger:
        checks.append(Check(
            f"{name}: unit", WARN,
            f"{UNIT} {status.unit_enabled or 'unknown'}, "
            f"linger {'on' if status.linger else 'off'} — it will not come up at boot",
        ))
    elif status.unarmed:
        # Not a fault. The stub exits 78 on purpose, which puts the unit in
        # `failed`, and calling that broken would be calling the absence of an
        # agent a malfunction.
        checks.append(Check(
            f"{name}: agent", WARN,
            "unarmed — nothing is installed at ~/agent yet (docs/agents.md)",
        ))
    elif status.health == "failed":
        checks.append(Check(
            f"{name}: agent", FAIL,
            f"unit is {status.unit_state}, result {status.last_result} — "
            f"`fleetix logs {name}` says why",
        ))
    elif (status.restarts or 0) >= RESTART_ALARM:
        checks.append(Check(
            f"{name}: agent", WARN,
            f"{status.restarts} restarts — running, but not for long at a time",
        ))
    else:
        checks.append(Check(
            f"{name}: agent", OK,
            f"{status.agent_program or 'running'}, up {fleet.uptime(status.since)}, "
            f"{status.restarts} restart(s)",
        ))

    return checks


def _declared_readable(config: Config, name: str, home: Path) -> Check | None:
    """Whether a principal can read what its declaration put in its home.

    Those files are the operator's, reachable by the principal only through its
    own group, which set-gid on the directory supplies — but only to a file
    created after the set-gid was. An apply rewrites a file only when its
    content differs, so one written before then keeps its old group for good.
    lead-engineer's `.config/agent/env` sat as `fleet-ops` for a month, and its
    loop said "Permission denied" every start and ran without its settings.
    """
    try:
        spec = declare.load(config, name)
    except FileNotFoundError:
        return None
    unreadable = []
    for relative in declare.declared_files(spec):
        target = home / relative
        if sysops.stat_privileged(target) is None:
            continue        # missing is an apply's job, and `apply --plan` says so
        if not sysops.is_readable_by(name, str(target)):
            unreadable.append(str(relative))
    if unreadable:
        return Check(
            f"{name}: declared files", FAIL,
            f"{name} cannot read {', '.join(unreadable)} — usually a group other "
            f"than {provision.own_group(name)}, from before the home was set-gid. "
            "Recreate the file in place (copy beside it, rename over) so it "
            "inherits the group",
        )
    return Check(f"{name}: declared files", OK, "can read everything declared for it")


def run(config: Config, registry: Registry) -> list[Check]:
    checks: list[Check] = [_duplicate_runners(config)]
    reason = sysops.sudo_unavailable()
    if reason:
        # Every per-principal check reads inside a 0700 home or a principal's own
        # bus. Run without sudo they would all fail, and a check that fails for
        # want of looking says something false about the principal.
        return checks + _registry_vs_machine(config, registry) + [Check(
            "sudo", FAIL,
            f"unavailable, {reason} — doctor needs it to check anything about a "
            "principal, so none was checked",
        )]
    checks += _shared_dir(config)
    checks += _ops_group(config, registry)
    checks += _fleetixd(config)
    checks += _registry_vs_machine(config, registry)
    for status in fleet.gather(config, registry, include_retired=False):
        checks += _principal(status, config)
    return checks
