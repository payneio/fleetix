"""The operator's side of the fleet.

Four sources have to be joined to answer "what is my fleet doing": the registry,
`passwd`, each principal's own systemd user manager, and docket. This is that
join, plus the two commands that change anything — `provision` and `retire`.

Read-only commands never need `sudo` for the journal (payne is in `adm`) but do
need it to look inside a 0700 home. That is the design showing through: the
operator cannot read a principal's home by accident, only by asking.
"""

from __future__ import annotations

import os
import shutil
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
from fleetix.config import Config, load
from fleetix.docket import Docket
from fleetix.registry import PolicyError, Registry

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Fleets, with Unix. Provision, retire and watch agents that are Unix principals.",
)
console = Console()

HEALTH_STYLE = {
    "ok": "green",
    "paused": "yellow",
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


def _inbox_cell(status: fleet.Status) -> str:
    """What the register says is in front of this principal, in as few words.

    `offered` and `accepted` are different situations: one is work it has not
    answered yet, the other is a promise it has made. Collapsing them into a
    single count would hide the distinction the protocol exists for.
    """
    if not status.docket_ok:
        return "—"
    parts = []
    if status.offered:
        parts.append(f"{status.offered} offered")
    if status.accepted:
        parts.append(f"{status.accepted} taken")
    return ", ".join(parts) or "empty"


def _table(statuses: list[fleet.Status]) -> Table:
    table = Table(box=None, pad_edge=False, header_style="bold")
    for column in ("NAME", "UID", "AGENT", "STATE", "LAST RUN", "INBOX", "PARTY"):
        table.add_column(column, no_wrap=True)
    for status in statuses:
        agent = status.agent_program or (status.principal.agent or "?").split()[0]
        table.add_row(
            status.name,
            str(status.uid),
            agent.removesuffix("-agent").removesuffix(".sh"),
            Text(status.health, style=HEALTH_STYLE.get(status.health, "")),
            fleet.since(status.last_run),
            _inbox_cell(status),
            (status.party or "").replace("wild-life:person:", "")[:8] or "—",
        )
    return table


@app.command("ls")
def list_principals(
    watch: bool = typer.Option(False, "--watch", "-w", help="redraw every few seconds"),
    all_: bool = typer.Option(False, "--all", "-a", help="include retired principals"),
    interval: float = typer.Option(5.0, help="seconds between redraws with --watch"),
) -> None:
    """The fleet, one row per principal."""
    config = _config()
    registry = _registry(config)
    register = Docket(config)

    def snapshot() -> Table:
        return _table(fleet.gather(config, registry, register, include_retired=all_))

    if not watch:
        console.print(snapshot())
        return
    with Live(snapshot(), console=console, refresh_per_second=4) as live:
        try:
            while True:
                time.sleep(interval)
                registry_reloaded = Registry.load(config.registry_path)
                live.update(_table(fleet.gather(
                    config, registry_reloaded, register, include_retired=all_)))
        except KeyboardInterrupt:
            pass


# ------------------------------------------------------------------- show


@app.command()
def show(name: str) -> None:
    """One principal in full: its row, its agent, its unit, its inbox, its journal."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    register = Docket(config)
    status = fleet.status_of(person, config, register, register.identities())

    console.print(f"[bold]{person.name}[/bold]  uid {person.uid}  "
                  f"[{HEALTH_STYLE.get(status.health, '')}]{status.health}[/]")
    console.print(f"  principal_id  {person.principal_id or '—'}")
    console.print(f"  valid         {person.valid_from or '?'} → {person.valid_to or 'open'}")
    console.print(f"  credentials   {', '.join(person.credentials) or '—'}"
                  "   [dim](names only; values live in its own 0600 file)[/dim]")
    console.print(f"  docket        {status.party or 'unregistered'}")
    if person.notes:
        console.print(f"  notes         {str(person.notes).strip()}")

    console.print("\n[bold]what it runs[/bold]   [dim]~/agent — the principal's own file[/dim]")
    console.print(f"  program       {status.agent_program or '(unreadable)'}")
    for key, value in (status.agent_env or {}).items():
        console.print(f"  {key.lower():<13} {value}")

    console.print("\n[bold]its user manager[/bold]")
    console.print(f"  timer         {status.timer_state or '—'} ({status.timer_enabled or '—'})"
                  f", linger {'on' if status.linger else 'off'}")
    console.print(f"  last run      {fleet.since(status.last_run)}"
                  f", result {status.last_result or '—'}")

    if status.party:
        entries = register.entries(status.party)
        console.print("\n[bold]inbox[/bold]")
        _print_entries(Docket.inbox(entries, status.party))

    console.print("\n[bold]journal[/bold]   [dim]journalctl _UID="
                  f"{person.uid} — written by journald, not by the agent[/dim]")
    result = sysops.journal(person.uid, lines=10)
    for line in (result.out or "(nothing)").splitlines():
        console.print(f"  [dim]{line}[/dim]")


def _print_entries(entries: list[dict]) -> None:
    if not entries:
        console.print("  [dim](empty)[/dim]")
        return
    table = Table(box=None, pad_edge=False, header_style="bold", padding=(0, 1))
    for column in ("STATE", "SUBJECT", "QUIET", "LAST MOVE"):
        table.add_column(column)
    for entry in entries:
        moves = entry.get("moves") or []
        last = moves[-1] if moves else {}
        quiet = entry.get("quiet_for_seconds")
        table.add_row(
            entry.get("state", "?"),
            entry.get("subject_label") or entry.get("subject", "?"),
            f"{int(quiet // 60)}m" if quiet else "—",
            f"{last.get('move', '—')} by {(last.get('by') or '').split(':')[-1][:8]}",
        )
    console.print(table)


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


# ------------------------------------------------------------------ inbox


@app.command()
def inbox(name: str = typer.Argument(None, help="one principal, or all of them")) -> None:
    """What the register says each principal has been offered and taken on."""
    config = _config()
    registry = _registry(config)
    register = Docket(config)
    if not register.reachable():
        console.print(f"[yellow]docket unreachable at {config.docket_url}[/yellow]")
        raise typer.Exit(1)
    identities = register.identities()
    people = [_principal_or_exit(registry, name)] if name \
        else registry.principals(include_retired=False)
    for person in people:
        status = fleet.status_of(person, config, register, identities)
        console.print(f"[bold]{person.name}[/bold]  {status.party or '(unregistered)'}")
        if status.party:
            _print_entries(Docket.inbox(register.entries(status.party), status.party))
        console.print()


# ----------------------------------------------------------------- doctor


@app.command()
def doctor() -> None:
    """Check the things that have gone wrong here before."""
    config = _config()
    registry = _registry(config)
    checks = doctor_mod.run(config, registry, Docket(config))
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
    secret: str = typer.Option(..., "--secret", help="secret holding its worker token"),
    extra: list[str] = typer.Option([], "--extra", help="further secrets, by name"),
    agent: str = typer.Option("reference", "--agent", help="agent program, by name or path"),
    runtime: str = typer.Option("claude", "--runtime"),
    model: str = typer.Option("sonnet", "--model"),
    party: str = typer.Option(None, "--party", help="the Wild Life Person id it acts as"),
    schedule: str = typer.Option("*:0/1", "--schedule", help="OnCalendar for its timer"),
    workspace_src: Path = typer.Option(None, "--workspace-src"),
    notes: str = typer.Option(None, "--notes", help="recorded in the registry"),
    plan: bool = typer.Option(False, "--plan", help="print the steps and change nothing"),
    force: bool = typer.Option(False, "--force", help="proceed despite warnings"),
) -> None:
    """Give a principal a uid, a home, a credential and a user manager."""
    config = _config()
    registry = _registry(config)
    worker = provision.Provisioner(
        config=config, registry=registry, name=name, token_secret=secret,
        extra_secrets=list(extra), agent=agent, runtime=runtime, model=model,
        party_person_id=party, schedule=schedule, workspace_src=workspace_src,
        notes=notes, emit=_say,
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
    console.print(f"\n[green]{person.name} is uid {person.uid}.[/green] "
                  f"Watch it: [bold]fleetix logs {person.name} -f[/bold]")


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
def run(name: str) -> None:
    """Tick a principal now, instead of waiting for its timer."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    result = sysops.as_user(person.name, "systemctl", "--user", "start", fleet.SERVICE)
    if not result.ok:
        console.print(f"[red]{result.err or result.out}[/red]")
        raise typer.Exit(1)
    console.print(f"ticked {person.name}; see [bold]fleetix logs {person.name}[/bold]")


@app.command()
def pause(name: str) -> None:
    """Stop a principal's timer. Its account, home and credential are untouched."""
    _timer(name, "disable")


@app.command()
def resume(name: str) -> None:
    """Start a principal's timer again."""
    _timer(name, "enable")


def _timer(name: str, verb: str) -> None:
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    result = sysops.as_user(person.name, "systemctl", "--user", verb, "--now", fleet.TIMER)
    if not result.ok:
        console.print(f"[red]{result.err or result.out}[/red]")
        raise typer.Exit(1)
    console.print(f"{person.name}: timer {'off' if verb == 'disable' else 'on'}")


@app.command()
def edit(name: str) -> None:
    """Edit a principal's `~/agent` — its own file, which decides what runs."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    editor = os.environ.get("EDITOR", "vi")
    console.print(f"[dim]editing /home/{person.name}/agent as {person.name} — this file is "
                  "the principal's, and it is where the runtime is chosen[/dim]")
    subprocess.run(["sudo", "-u", person.name, editor, f"/home/{person.name}/agent"])


@app.command()
def sync() -> None:
    """Reinstall the shared parts to the shared dir. Idempotent."""
    config = _config()
    provision.sync_shared(config, _say)
    console.print(f"[green]{config.shared_dir} is current.[/green]")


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

docket_url = "http://127.0.0.1:9006"
docket_socket = "/run/docket/docket.sock"
wild_life_api_url = "http://localhost:9005"

# How a secret is read. Fleetix must not depend on Wild PC — this is the default
# on this box, not a requirement. Anything that prints the value on stdout works.
secret_command = "wildpc secret get {{name}}"

git_owner = "{owner}"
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
            registry = Registry.blank(registry_path)
            registry.save()
            _say(f"created an empty registry at {registry_path}")

    config_dir = paths.user_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    paths.user_agents_dir().mkdir(parents=True, exist_ok=True)
    config_file = paths.user_config_file()
    if config_file.exists():
        _say(f"settings already at {config_file}")
    else:
        config_file.write_text(DEFAULT_CONFIG.format(
            registry=registry_path, owner=config.git_owner))
        _say(f"wrote {config_file}")

    repo_agents = Path.cwd() / "agent"
    for candidate in sorted(repo_agents.glob("*.sh")) if repo_agents.is_dir() else []:
        if candidate.name in {"reference.sh", "docket.sh"}:
            continue  # shipped with the package; not the operator's to keep
        target = paths.user_agents_dir() / candidate.name
        if not target.exists():
            shutil.copy2(candidate, target)
            _say(f"moved {candidate.name} -> {target}")

    console.print("\n[green]fleetix is set up.[/green] "
                  "The repo holds code; the fleet lives on the box.")
    console.print(f"  registry  {registry_path}")
    console.print(f"  settings  {config_file}")
    console.print(f"  agents    {paths.user_agents_dir()}")


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
