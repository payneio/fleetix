"""Checks for the things that have actually gone wrong here.

Not a generic health check. Every item below is either a property the design
claims (isolation, modes, one binding per uid) or an incident that has already
happened on this box once — a retired job re-armed by a declarative apply, a
shared runner left installed, an agent that stopped working and told only
`journalctl`.

A check reports what is, and never repairs. `fleetix sync` is where repair lives.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fleetix import fleet, sysops
from fleetix.config import Config
from fleetix.docket import Docket
from fleetix.provision import FORBIDDEN, RETIRED_SHARED_RUNNER
from fleetix.registry import Registry

OK, WARN, FAIL = "ok", "warn", "fail"

#: How many missed ticks before an agent counts as stalled. The timer is a
#: minute, so this is an hour of silence.
STALL_SECONDS = 3600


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
    checks = []
    stale = config.shared_dir / RETIRED_SHARED_RUNNER
    if stale.exists():
        checks.append(Check(
            "shared runner", FAIL,
            f"{stale} is installed — a shared runner that lists runtimes is what "
            "docs/contract.md exists to forbid. `fleetix sync` removes it.",
        ))
    else:
        checks.append(Check("shared runner", OK, "no shared runner installed"))

    drifted = []
    for name, source in config.agents_available().items():
        target = config.shared_dir / config.installed_name(name)
        if not target.exists():
            drifted.append(f"{target} missing")
        elif target.read_bytes() != source.read_bytes():
            drifted.append(f"{target} differs from {source}")
    checks.append(
        Check("shared parts", WARN, "; ".join(drifted) + " — run `fleetix sync`")
        if drifted else Check("shared parts", OK, f"{config.shared_dir} matches source")
    )
    return checks


def _registry_vs_machine(config: Config, registry: Registry) -> list[Check]:
    checks = []
    accounts = sysops.accounts_in_range(config.uid_min, config.uid_max)
    rows = {person.uid: person for person in registry.principals()}

    missing = [
        f"{p.name} ({p.uid})" for p in registry.principals(include_retired=False)
        if p.uid not in accounts
    ]
    checks.append(
        Check("accounts", FAIL, "in the registry but not on the machine: " + ", ".join(missing))
        if missing else Check("accounts", OK, f"{len(rows)} rows, all active ones present")
    )

    stray = [f"{name} ({uid})" for uid, name in accounts.items() if uid not in rows]
    checks.append(
        Check("unregistered accounts", FAIL,
              "in the fleetix range but not in the registry: " + ", ".join(stray))
        if stray else Check("unregistered accounts", OK, "no uid in range is unaccounted for")
    )

    mismatched = [
        f"{p.name} is uid {p.uid} in the registry, {accounts[p.uid]!r} in passwd"
        for p in registry.principals() if p.uid in accounts and accounts[p.uid] != p.name
    ]
    if mismatched:
        checks.append(Check("uid bindings", FAIL, "; ".join(mismatched)))

    highest = max(rows, default=config.uid_min - 1)
    checks.append(
        Check("next_uid", FAIL,
              f"next_uid {registry.next_uid} is not past the highest allocated uid {highest} "
              "— a uid is about to be reused (docs/uid-policy.md)")
        if registry.next_uid <= highest
        else Check("next_uid", OK, f"{registry.next_uid}, past every allocation")
    )
    return checks


def _docket(config: Config, registry: Registry, register: Docket) -> list[Check]:
    if not register.reachable():
        return [Check("docket", WARN, f"{config.docket_url} unreachable — "
                                      "principals fall back to a bearer token")]
    identities = register.identities()
    if identities is None:
        return [Check("docket", WARN, "could not list identities (token?)")]
    known = {row["uid"]: row for row in identities}
    problems = []
    for person in registry.principals(include_retired=False):
        row = known.get(person.uid)
        if row is None:
            problems.append(f"{person.name} ({person.uid}) is not registered")
        elif row.get("revoked_at"):
            problems.append(f"{person.name} was revoked on {row['revoked_at']}")
    live = {person.uid for person in registry.principals(include_retired=False)}
    for uid, row in known.items():
        if uid not in live and not row.get("revoked_at"):
            problems.append(f"uid {uid} ({row.get('label')}) is registered but not active here")
    return [
        Check("docket identities", WARN, "; ".join(problems)) if problems
        else Check("docket identities", OK, f"{len(known)} uid bindings agree with the registry")
    ]


def _principal(status: fleet.Status) -> list[Check]:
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
        (home, "700", name),
        (home / ".config/fleet/env", "600", name),
        (home / "agent", "700", name),
    ):
        stat = sysops.stat_privileged(path)
        if stat is None:
            wrong.append(f"{path} missing")
            continue
        actual_mode, actual_owner, _ = stat
        if actual_mode != mode or actual_owner != owner:
            wrong.append(f"{path} is {actual_mode} {actual_owner}, wanted {mode} {owner}")
    checks.append(
        Check(f"{name}: modes", FAIL, "; ".join(wrong)) if wrong
        else Check(f"{name}: modes", OK, "home 0700, credential 0600, agent 0700, all its own")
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

    # The registry records which credentials a principal was given. The env file
    # is what it actually holds. They drift, and the registry is what anyone
    # reads to answer "what can this agent reach".
    # The first recorded credential is the *secret* holding the worker token; the
    # env file writes it under the contract-level name WILD_LIFE_WORKER_TOKEN.
    # Every other credential keeps its own name in both places.
    held = set(sysops.credential_names(name))
    recorded = set(status.principal.credentials[1:]) | {"WILD_LIFE_WORKER_TOKEN"}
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

    if status.timer_enabled != "enabled" or not status.linger:
        checks.append(Check(
            f"{name}: timer", WARN,
            f"timer {status.timer_enabled or 'unknown'}, "
            f"linger {'on' if status.linger else 'off'} — it will not tick",
        ))
    elif status.last_run is None:
        checks.append(Check(f"{name}: ticks", WARN, "no run recorded yet"))
    else:
        quiet = (datetime.now(tz=timezone.utc) - status.last_run).total_seconds()
        checks.append(
            Check(f"{name}: ticks", WARN,
                  f"last run {fleet.since(status.last_run)} — stalled, and a job that "
                  "stops working tells only journalctl")
            if quiet > STALL_SECONDS
            else Check(f"{name}: ticks", OK, f"last run {fleet.since(status.last_run)}, "
                                             f"result {status.last_result or 'unknown'}")
        )
    if status.health == "failed":
        checks.append(Check(
            f"{name}: last result", FAIL,
            f"unit is {status.service_state}, result {status.last_result} — "
            f"`fleetix logs {name}` says why",
        ))
    return checks


def run(config: Config, registry: Registry, register: Docket) -> list[Check]:
    checks: list[Check] = [_duplicate_runners(config)]
    checks += _shared_dir(config)
    checks += _registry_vs_machine(config, registry)
    checks += _docket(config, registry, register)
    for status in fleet.gather(config, registry, register, include_retired=False):
        checks += _principal(status)
    return checks
