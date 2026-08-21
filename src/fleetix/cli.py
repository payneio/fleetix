"""The operator's side of the fleet.

Three sources have to be joined to answer "what is on this machine": the
registry, `passwd`, and each principal's own systemd user manager. This is that
join, plus the two commands that change anything — `provision` and `retire`.

What an agent is *doing* is not here, and cannot be: fleetix does not know what
work is. Ask whatever the agent talks to.

Read-only commands never need `sudo` for the journal (payne is in `adm`) but do
need it to look inside a 0700 home. That is the design showing through: the
operator cannot read a principal's home by accident, only by asking.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import typer
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text

from fleetix import doctor as doctor_mod
from fleetix import fleet, paths, provision, sysops
from fleetix.config import Config, load, parse_secret
from fleetix.registry import PolicyError, Registry, _inline

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Fleets, with Unix. Provision, retire and watch agents that are Unix principals.",
)
console = Console()

HEALTH_STYLE = {
    "ok": "green",
    "unarmed": "cyan",
    "stopped": "yellow",
    "failed": "red",
    "missing": "red",
    "retired": "dim",
}


def _config() -> Config:
    return load()


def _registry(config: Config) -> Registry:
    try:
        return Registry.load(config.registry_path)
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)


def _principal_or_exit(registry: Registry, name: str):
    person = registry.get(name)
    if person is None:
        known = ", ".join(p.name for p in registry.principals())
        console.print(f"[red]no principal named {name!r}[/red] — known: {known}")
        raise typer.Exit(1)
    return person


def _say(message: str) -> None:
    console.print(f"  {message}")


# --------------------------------------------------------------------- ls


def _table(statuses: list[fleet.Status]) -> Table:
    table = Table(box=None, pad_edge=False, header_style="bold")
    for column in ("NAME", "UID", "AGENT", "STATE", "UPTIME", "RESTARTS"):
        table.add_column(column, no_wrap=True)
    for status in statuses:
        table.add_row(
            status.name,
            str(status.uid),
            status.agent_program or "—",
            Text(status.health, style=HEALTH_STYLE.get(status.health, "")),
            fleet.uptime(status.since) if status.health == "ok" else "—",
            str(status.restarts) if status.health == "ok" else "—",
        )
    return table


def _as_dict(status: fleet.Status) -> dict:
    """One principal, for something else to join against.

    Everything here is fleetix's to know. Nothing here is about the work: that
    belongs to whatever the agent talks to, and this is the key it joins on.
    """
    person = status.principal
    return {
        "name": person.name,
        "uid": person.uid,
        "principal_id": person.principal_id,
        "valid_from": person.valid_from,
        "valid_to": person.valid_to,
        "credentials": list(person.credentials),
        "state": status.health,
        "agent": status.agent_program,
        "unarmed": status.unarmed,
        "unit_state": status.unit_state,
        "unit_enabled": status.unit_enabled,
        "since": status.since.isoformat() if status.since else None,
        "restarts": status.restarts,
        "linger": status.linger,
    }


@app.command("ls")
def list_principals(
    watch: bool = typer.Option(False, "--watch", "-w", help="redraw every few seconds"),
    all_: bool = typer.Option(False, "--all", "-a", help="include retired principals"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable, one object per principal"),
    interval: float = typer.Option(5.0, help="seconds between redraws with --watch"),
) -> None:
    """The fleet, one row per principal."""
    config = _config()
    registry = _registry(config)

    if as_json:
        rows = [_as_dict(s) for s in fleet.gather(config, registry, include_retired=all_)]
        console.print_json(json.dumps(rows))
        return

    def snapshot() -> Table:
        return _table(fleet.gather(config, registry, include_retired=all_))

    if not watch:
        console.print(snapshot())
        return
    with Live(snapshot(), console=console, refresh_per_second=4) as live:
        try:
            while True:
                time.sleep(interval)
                live.update(_table(fleet.gather(
                    config, Registry.load(config.registry_path), include_retired=all_)))
        except KeyboardInterrupt:
            pass


# ------------------------------------------------------------------- show


@app.command()
def show(name: str) -> None:
    """One principal in full: its row, what it runs, its unit, its journal."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    status = fleet.status_of(person, config)

    console.print(f"[bold]{person.name}[/bold]  uid {person.uid}  "
                  f"[{HEALTH_STYLE.get(status.health, '')}]{status.health}[/]")
    console.print(f"  principal_id  {person.principal_id or '—'}")
    console.print(f"  valid         {person.valid_from or '?'} → {person.valid_to or 'open'}")
    console.print(f"  credentials   {', '.join(person.credentials) or '—'}"
                  "   [dim](names only; values live in its own 0600 file)[/dim]")
    if person.notes:
        console.print(f"  notes         {str(person.notes).strip()}")

    console.print("\n[bold]what it runs[/bold]   [dim]~/agent — the principal's own file[/dim]")
    if status.unarmed:
        console.print("  [cyan]unarmed[/cyan] — nothing installed yet. Replace "
                      f"/home/{person.name}/agent (docs/agents.md).")
    else:
        console.print(f"  program       {status.agent_program or '(unreadable)'}")

    console.print("\n[bold]its user manager[/bold]")
    console.print(f"  unit          {status.unit_state or '—'} ({status.unit_enabled or '—'})"
                  f", linger {'on' if status.linger else 'off'}")
    console.print(f"  up            {fleet.uptime(status.since)}"
                  f", {status.restarts} restart(s), last result {status.last_result or '—'}")

    console.print("\n[bold]journal[/bold]   [dim]journalctl _UID="
                  f"{person.uid} — written by journald, not by the agent[/dim]")
    result = sysops.journal(person.uid, lines=10)
    for line in (result.out or "(nothing)").splitlines():
        console.print(f"  [dim]{line}[/dim]")


# ------------------------------------------------------------------- logs


@app.command()
def logs(
    name: str,
    follow: bool = typer.Option(False, "-f", "--follow"),
    lines: int = typer.Option(40, "-n", "--lines"),
) -> None:
    """The journal for a principal's uid — provenance the agent did not write."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    if follow:
        sysops.journal(person.uid, lines=lines, follow=True)  # replaces this process
    result = sysops.journal(person.uid, lines=lines)
    console.print(result.out or "(nothing)", highlight=False)


# ----------------------------------------------------------------- doctor


@app.command()
def doctor() -> None:
    """Check the things that have gone wrong here before."""
    config = _config()
    registry = _registry(config)
    checks = doctor_mod.run(config, registry)
    marks = {"ok": "[green]ok  [/green]", "warn": "[yellow]warn[/yellow]", "fail": "[red]FAIL[/red]"}
    for check in checks:
        console.print(f"{marks[check.state]}  {check.name:<24} {check.detail}")
    bad = [c for c in checks if c.bad]
    console.print()
    if bad:
        console.print(f"[bold]{len(bad)} of {len(checks)} checks want attention.[/bold]")
        raise typer.Exit(1)
    console.print(f"[green]all {len(checks)} checks pass.[/green]")


# -------------------------------------------------------------- lifecycle


def provision_(
    name: str = typer.Argument(..., help="the principal's name"),
    secret: list[str] = typer.Option(
        [], "--secret",
        help="a credential as NAME=SECRET, or SECRET when the two are the same. Repeatable.",
    ),
    principal_id: str = typer.Option(None, "--principal-id", help="the identity this uid binds"),
    restart_sec: int = typer.Option(None, "--restart-sec",
                                    help="seconds before ~/agent is started again after it exits"),
    notes: str = typer.Option(None, "--notes", help="recorded in the registry"),
    plan: bool = typer.Option(False, "--plan", help="print the steps and change nothing"),
    force: bool = typer.Option(False, "--force", help="proceed despite warnings"),
) -> None:
    """Give a principal a uid, a home, a credential and a user manager.

    What it does NOT give it is an agent. `~/agent` is written once as a stub;
    installing something there is a separate, deliberate step.
    """
    config = _config()
    registry = _registry(config)
    try:
        secrets = [parse_secret(spec) for spec in secret]
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    worker = provision.Provisioner(
        config=config, registry=registry, name=name, secrets=secrets,
        principal_id=principal_id, restart_sec=restart_sec, notes=notes, emit=_say,
    )

    if plan:
        console.print(f"[bold]fleetix provision {name}[/bold] would:")
        for step in worker.describe():
            console.print(f"  · {step}")
        console.print("\n[dim]nothing was changed[/dim]")
        return

    problems = worker.check()
    if problems and not force:
        for problem in problems:
            console.print(f"[yellow]· {problem}[/yellow]")
        console.print("\nfix these, or pass --force.")
        raise typer.Exit(1)

    try:
        person = worker.run()
    except (PolicyError, sysops.Denied, RuntimeError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(f"\n[green]{person.name} is uid {person.uid}, and unarmed.[/green]")
    console.print(f"  Install an agent at [bold]/home/{person.name}/agent[/bold] "
                  "(0700, owned by it), then:")
    console.print(f"  [bold]fleetix resume {person.name}[/bold]")


app.command("provision")(provision_)


@app.command()
def retire(
    name: str,
    purge_home: bool = typer.Option(False, "--purge-home", help="remove /home/<name> too"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Retire a principal. The uid is kept forever — there is no flag that frees it."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    if not yes:
        console.print(f"Retire [bold]{person.name}[/bold] (uid {person.uid})"
                      + (" and delete its home" if purge_home else "") + "?")
        console.print("[dim]The uid is never freed and never reused: journal entries and "
                      "files it left behind keep that number.[/dim]")
        typer.confirm("Continue", abort=True)
    try:
        retired = provision.retire(config, registry, name, purge_home=purge_home, emit=_say)
    except (PolicyError, sysops.Denied) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(f"\n[green]{retired.name} retired {retired.valid_to}.[/green]")


@app.command()
def restart(name: str) -> None:
    """Start `~/agent` again — after installing one, or to pick up an edit."""
    _unit(name, "restart")


@app.command()
def pause(name: str) -> None:
    """Stop a principal and keep it stopped across a reboot.

    Its account, home and credential are untouched; only the unit is off.
    """
    _unit(name, "disable", now=True)


@app.command()
def resume(name: str) -> None:
    """Start a principal, and have it come up with the machine again."""
    _unit(name, "enable", now=True)


def _unit(name: str, verb: str, now: bool = False) -> None:
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    args = ["systemctl", "--user", verb] + (["--now"] if now else []) + [provision.UNIT]
    result = sysops.as_user(person.name, *args)
    if not result.ok:
        console.print(f"[red]{result.err or result.out}[/red]")
        raise typer.Exit(1)
    console.print(f"{person.name}: {verb}d — see [bold]fleetix logs {person.name}[/bold]")


@app.command()
def edit(name: str) -> None:
    """Edit a principal's `~/agent` — its own file, which decides what runs."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    editor = os.environ.get("EDITOR", "vi")
    console.print(f"[dim]editing /home/{person.name}/agent as {person.name} — this file is "
                  "the principal's, and it decides everything fleetix does not[/dim]")
    subprocess.run(["sudo", "-u", person.name, editor, f"/home/{person.name}/agent"])
    console.print(f"run [bold]fleetix restart {person.name}[/bold] to pick it up")


# ------------------------------------------------------------------- init


DEFAULT_CONFIG = """\
# Fleetix — the operator's settings. Machine-wide defaults may be set in
# /etc/fleetix/config.toml; this file overrides them, and FLEETIX_* in the
# environment overrides both.
#
# The registry is not here on purpose: a uid is a fact about this machine, not a
# preference of one account. See docs/uid-policy.md.

registry_path = "{registry}"
shared_dir = "/srv/fleet"
group = "fleet"
uid_range = [40000, 40999]

# Seconds before systemd starts ~/agent again after it exits. The agent is meant
# to keep running, so this is how long a fault waits, not a schedule.
restart_sec = 10

# How a secret is read. Fleetix must not depend on Wild PC — this is the default
# on this box, not a requirement. Anything that prints the value on stdout works.
secret_command = "wildpc secret get {{name}}"
"""


@app.command()
def init(
    from_repo: Path = typer.Option(None, "--from", help="a principals.yaml to adopt"),
) -> None:
    """Create the config and registry locations, adopting an existing registry."""
    config = Config()
    registry_path = config.registry_path

    if registry_path.exists():
        _say(f"registry already at {registry_path}")
    else:
        sysops.sudo("install", "-d", "-o", "root", "-g", "root", "-m", "0755",
                    str(registry_path.parent))
        source = from_repo or (Path.cwd() / "principals.yaml")
        if source.is_file():
            sysops.sudo("install", "-o", "root", "-g", "root", "-m", "0644",
                        str(source), str(registry_path))
            _say(f"adopted {source} -> {registry_path}")
        else:
            Registry.blank(registry_path).save()
            _say(f"created an empty registry at {registry_path}")

    paths.user_config_dir().mkdir(parents=True, exist_ok=True)
    config_file = paths.user_config_file()
    if config_file.exists():
        _say(f"settings already at {config_file}")
    else:
        config_file.write_text(DEFAULT_CONFIG.format(registry=registry_path))
        _say(f"wrote {config_file}")

    provision.ensure_shared_dir(load(), _say)

    console.print("\n[green]fleetix is set up.[/green] "
                  "The repo holds code; the fleet lives on the box.")
    console.print(f"  registry  {registry_path}")
    console.print(f"  settings  {config_file}")


@app.command()
def migrate(
    apply: bool = typer.Option(False, "--apply", help="do it; without this, only say what it would do"),
) -> None:
    """One-off: move principals off the retired polling shape.

    Fleetix used to run each principal on a `fleet-agent.timer` that started a
    oneshot service, which execed a docket-speaking agent that fleetix itself
    installed under the shared dir. All three of those are gone. This converts
    what is on the machine: the timer is removed, the unit becomes a service that
    comes up at boot, and `~/agent` goes back to being an unarmed stub — because
    the program it used to exec no longer exists, and a dangling exec is worse
    than an honest blank.

    Credentials, workspaces and homes are untouched. Delete this command once it
    has been run.
    """
    config = _config()
    registry = _registry(config)
    verb = "" if apply else "[dim](would)[/dim] "

    for person in registry.principals(include_retired=False):
        name = person.name
        if sysops.uid_of(name) is None:
            continue
        console.print(f"[bold]{name}[/bold] (uid {person.uid})")
        home = Path(f"/home/{name}")
        timer = home / f".config/systemd/user/{provision.RETIRED_TIMER}"
        held = sysops.credential_names(name)

        console.print(f"  {verb}disable and remove {provision.RETIRED_TIMER}")
        console.print(f"  {verb}rewrite {provision.UNIT} as a service "
                      f"(Restart=always, RestartSec={config.restart_sec})")
        console.print(f"  {verb}replace ~/agent with the unarmed stub")
        console.print(f"  [dim]keeping {len(held)} credential(s): {', '.join(held) or 'none'}[/dim]")
        if not apply:
            continue

        sysops.as_user(name, "systemctl", "--user", "disable", "--now",
                       provision.RETIRED_TIMER)
        sysops.sudo("rm", "-f", str(timer), check=False)
        sysops.write_privileged(
            home / f".config/systemd/user/{provision.UNIT}",
            provision.SERVICE_TEMPLATE.format(
                name=name, restart_sec=config.restart_sec,
                no_restart=provision.NO_RESTART_STATUS),
            f"{name}:{config.group}", "0644",
        )
        sysops.write_privileged(home / "agent", provision.STUB.format(name=name),
                                f"{name}:{config.group}", "0700")
        sysops.as_user(name, "systemctl", "--user", "daemon-reload")
        provision.enable_unit(name, _say)

        # The old provisioner wrote the first secret under one hardcoded name,
        # `WILD_LIFE_WORKER_TOKEN`, and recorded only the secret it came from —
        # so the registry and the env file named different things and neither
        # said both. Knowing that convention is what a one-off migration is for.
        recorded = list(person.credentials)
        if recorded and recorded[0] not in held and "WILD_LIFE_WORKER_TOKEN" in held:
            recorded[0] = provision.spec("WILD_LIFE_WORKER_TOKEN", recorded[0])
            console.print(f"  recorded {recorded[0]}")
        registry.update(name, agent="unarmed", credentials=_inline(recorded))

    console.print()
    if apply:
        console.print("[green]migrated.[/green] Every principal is unarmed: install an "
                      "agent at ~/agent, then `fleetix restart <name>`.")
    else:
        console.print("[dim]nothing was changed — pass --apply[/dim]")


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
