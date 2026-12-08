"""The operator's side of the fleet.

Three sources have to be joined to answer "what is on this machine": the
registry, `passwd`, and each principal's own systemd user manager. This is that
join, plus the two commands that change anything — `provision` and `retire`.

What an agent is *doing* is not here, and cannot be: fleetix does not know what
work is. Ask whatever the agent talks to.

Read-only commands never need `sudo` for the journal (payne is in `adm`) or to
know whether an agent is running (the kernel says), but do need it to look inside
a 0700 home. That is the design showing through: the operator cannot read a
principal's home by accident, only by asking. Where `sudo` is unavailable, what
it would have read is shown as `?`, never as a guess.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import typer
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text

from fleetix import doctor as doctor_mod
from fleetix import declare, fleet, ops, paths, provision, sysops
from fleetix.config import Config, load, parse_secret
from fleetix.registry import PolicyError, Registry

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Fleets, with Unix. Provision, retire and watch agents that are Unix principals.",
)
console = Console()
err_console = Console(stderr=True)

HEALTH_STYLE = {
    "ok": "green",
    "unarmed": "cyan",
    "stopped": "yellow",
    "failed": "red",
    "missing": "red",
    "retired": "dim",
    "unknown": "magenta",
}

#: For something that could not be read, as opposed to something that is empty.
UNREAD = "?"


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
    # Last, and the only column allowed to be cut: a long description should cost
    # the roster nothing structurally. One row per principal is the point of `ls`.
    table.add_column("DESCRIPTION", no_wrap=True, overflow="ellipsis", max_width=48)
    for status in statuses:
        ok = status.health == "ok"
        table.add_row(
            status.name,
            str(status.uid),
            status.agent_program or ("—" if status.inspected else UNREAD),
            Text(status.health, style=HEALTH_STYLE.get(status.health, "")),
            fleet.uptime(status.since) if ok else "—",
            (UNREAD if status.restarts is None else str(status.restarts)) if ok else "—",
            Text(status.principal.description or "—", style="dim"),
        )
    return table


def _without_sudo_notice() -> None:
    """Say once that some of the picture is missing, and why — on stderr, so
    `--json` stays parseable."""
    reason = sysops.sudo_unavailable()
    if reason:
        err_console.print(f"[dim]no sudo ({reason}): {UNREAD} could not be read; "
                          "running or not is from the kernel[/dim]")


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
        "description": person.description,
        "credentials": list(person.credentials),
        "state": status.health,
        "agent": status.agent_program,
        "unarmed": status.unarmed,
        "unit_state": status.unit_state,
        "unit_enabled": status.unit_enabled,
        "since": status.since.isoformat() if status.since else None,
        "restarts": status.restarts,
        "linger": status.linger,
        "running": status.running,
        "last_exit": status.last_exit,
        "inspected": status.inspected,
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
    _without_sudo_notice()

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
    _without_sudo_notice()
    status = fleet.status_of(person, config)

    console.print(f"[bold]{person.name}[/bold]  uid {person.uid}  "
                  f"[{HEALTH_STYLE.get(status.health, '')}]{status.health}[/]")
    if person.description:
        console.print(f"  for           {str(person.description).strip()}")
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
        console.print(f"  program       {status.agent_program or '(unreadable)'}"
                      f"{'' if status.running else '   [dim](not running; from ~/agent)[/dim]'}")

    console.print("\n[bold]its user manager[/bold]")
    console.print(f"  unit          {status.unit_state or '—'} ({status.unit_enabled or '—'})"
                  f", linger {'on' if status.linger else 'off'}")
    restarts = UNREAD if status.restarts is None else status.restarts
    console.print(f"  up            {fleet.uptime(status.since)}"
                  f", {restarts} restart(s), last result {status.last_result or '—'}")
    if status.last_exit:
        record = status.last_exit
        at = float(record.get("at") or 0) or None
        stopped = fleet.ago(datetime.fromtimestamp(at, tz=timezone.utc)) if at else "?"
        console.print(f"  last stop     {record.get('result') or '?'} "
                      f"({record.get('code') or '?'} {record.get('status') or '?'}), {stopped}"
                      "   [dim]as its unit recorded it[/dim]")

    console.print("\n[bold]journal[/bold]   [dim]journalctl _UID="
                  f"{person.uid} — written by journald, not by the agent[/dim]")
    result = sysops.journal(person.uid, lines=10, since=person.valid_from)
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
        sysops.journal(person.uid, lines=lines, follow=True,  # replaces this process
                       since=person.valid_from)
    result = sysops.journal(person.uid, lines=lines, since=person.valid_from)
    console.print(result.out or "(nothing)", highlight=False)


# ----------------------------------------------------------------- doctor


@app.command()
def doctor() -> None:
    """Check the things that have gone wrong here before."""
    if not ops.am_root():
        try:
            reply = ops.ask({"verb": "doctor", "name": "fleet"})
        except ops.Unreachable as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if not reply.get("ok"):
            console.print(f"[red]{reply.get('error')}[/red]")
            raise typer.Exit(1)
        checks = [doctor_mod.Check(c["name"], c["state"], c.get("detail", ""))
                  for c in reply["checks"]]
        _print_checks(checks)
        return
    config = _config()
    registry = _registry(config)
    _print_checks(doctor_mod.run(config, registry))


def _print_checks(checks) -> None:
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

#: A purge searches the disks; on this box that takes minutes, not seconds.
PURGE_TIMEOUT = 1800.0


def provision_(
    name: str = typer.Argument(..., help="the principal's name"),
    secret: list[str] = typer.Option(
        [], "--secret",
        help="a credential as NAME=SECRET, or SECRET when the two are the same. Repeatable.",
    ),
    principal_id: str = typer.Option(None, "--principal-id", help="the identity this uid binds"),
    restart_sec: int = typer.Option(None, "--restart-sec",
                                    help="seconds before ~/agent is started again after it exits"),
    description: str = typer.Option(
        None, "--description", "-d",
        help="one line: what this principal is for. Shown by `ls`.",
    ),
    notes: str = typer.Option(None, "--notes", help="the longer story, shown by `show`"),
    plan: bool = typer.Option(False, "--plan", help="print the steps and change nothing"),
    force: bool = typer.Option(False, "--force", help="proceed despite warnings"),
    scratch: bool = typer.Option(
        False, "--scratch",
        help="a throwaway, for trying something: retiring it purges it and frees its uid",
    ),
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
        principal_id=principal_id, restart_sec=restart_sec,
        description=description, notes=notes, scratch=scratch, emit=_say,
    )

    if not plan and not ops.am_root():
        # The account, the credential file and the unit all need root. Ask.
        reply = _privileged({
            "verb": "provision", "name": name, "description": description,
            "principal_id": principal_id, "restart_sec": restart_sec,
            "secrets": list(secret), "scratch": scratch,
        }, lambda: {"ok": True})
        console.print(f"\n[green]{name} is a principal (uid {reply.get('uid')}), "
                      "and unarmed.[/green]")
        raise typer.Exit(0)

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
    """Retire a principal: stop it and close its row. Its uid stays held until
    `fleetix purge`; a --scratch principal is purged on the spot."""
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    if not yes:
        console.print(f"Retire [bold]{person.name}[/bold] (uid {person.uid})"
                      + (" and delete its home" if purge_home else "") + "?")
        console.print("[dim]The uid stays held until `fleetix purge` removes everything "
                      "that carries it.[/dim]")
        typer.confirm("Continue", abort=True)
    def direct() -> dict:
        try:
            retired = provision.retire(config, registry, name,
                                       purge_home=purge_home, emit=_say)
        except (PolicyError, sysops.Denied) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        return {"ok": True, "valid_to": str(retired.valid_to)}

    reply = _privileged({"verb": "retire", "name": name, "purge_home": purge_home}, direct,
                        timeout=PURGE_TIMEOUT if person.scratch else ops.TIMEOUT)
    console.print(f"\n[green]{name} retired {reply.get('valid_to')}.[/green]")
    console.print("[dim]The principal is retired. Its docket credential, any "
                  "wild-life token and any shared secret it held are still live — "
                  "those are revoked where they were issued.[/dim]")


@app.command()
def purge(
    name: str,
    delete_leftovers: bool = typer.Option(
        False, "--delete-leftovers", help="delete files it left outside its home"),
    chown_leftovers: str = typer.Option(
        None, "--chown-leftovers", metavar="USER:GROUP",
        help="give files it left outside its home to someone else"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Remove everything that carries a retired principal's ids, and free its uid.

    Account, home, crontab, its group, its subordinate ids, its state and ACL
    entries naming it go. Files it left in scratch space are deleted; files it
    left anywhere else stop the purge (and are listed) unless you say what to do
    with them. The uid can be given out again after the quarantine.
    """
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    if delete_leftovers and chown_leftovers:
        console.print("[red]one of --delete-leftovers or --chown-leftovers[/red]")
        raise typer.Exit(1)
    leftovers = "delete" if delete_leftovers else "chown" if chown_leftovers else "refuse"
    if not yes:
        console.print(f"Purge [bold]{person.name}[/bold] (uid {person.uid}): delete its "
                      f"account and home{' and its leftover files' if delete_leftovers else ''}?")
        typer.confirm("Continue", abort=True)

    def direct() -> dict:
        try:
            purged = provision.purge(config, registry, name, leftovers=leftovers,
                                     chown_to=chown_leftovers, emit=_say)
        except (PolicyError, sysops.Denied) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        return {"ok": True, "purged": str(purged.purged)}

    reply = _privileged({"verb": "purge", "name": name, "leftovers": leftovers,
                         "chown_to": chown_leftovers}, direct, timeout=PURGE_TIMEOUT)
    console.print(f"\n[green]{name} purged {reply.get('purged')}.[/green]")


@app.command()
def who(
    uid: int,
    at: str = typer.Option(None, "--at", help="a date (YYYY-MM-DD): who held it then"),
) -> None:
    """Who has held a uid, and when — how to read a journal line or a file owner
    once uids are reused."""
    config = _config()
    registry = _registry(config)
    holders = registry.holders(uid)
    if not holders:
        console.print(f"uid {uid} has never been a fleetix principal")
        raise typer.Exit(1)
    if at:
        held = registry.holder_at(uid, date.fromisoformat(at))
        console.print(held.name if held else f"nobody held uid {uid} on {at}")
        return
    for p in holders:
        state = ("purged " + str(p.purged)) if p.purged else (
            "retired" if p.valid_to else "active")
        console.print(f"{p.name:16} {p.valid_from} → {p.valid_to or 'open'}   {state}"
                      + ("   scratch" if p.scratch else ""))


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


def _privileged(request: dict, direct, timeout: float = ops.TIMEOUT) -> dict:
    """Do it, or ask fleetixd to. The caller never has to know which."""
    if ops.am_root():
        return direct()
    try:
        reply = ops.ask(request, timeout=timeout)
    except ops.Unreachable as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if not reply.get("ok"):
        console.print(f"[red]{reply.get('error', 'refused')}[/red]")
        raise typer.Exit(1)
    for line in reply.get("said", []):
        _say(line)
    return reply


def _unit(name: str, verb: str, now: bool = False) -> None:
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)
    asked = {"restart": "restart", "disable": "pause", "enable": "resume"}[verb]

    def direct() -> dict:
        args = ["systemctl", "--user", verb] + (["--now"] if now else []) + [provision.UNIT]
        result = sysops.as_user(person.name, *args)
        if not result.ok:
            console.print(f"[red]{result.err or result.out}[/red]")
            raise typer.Exit(1)
        return {"ok": True}

    _privileged({"verb": asked, "name": person.name}, direct)
    done = verb + ("ed" if verb.endswith("t") else "d")
    console.print(f"{person.name}: {done} — see [bold]fleetix logs {person.name}[/bold]")


@app.command()
def apply(
    name: str,
    plan: bool = typer.Option(False, "--plan", help="print what would change, change nothing"),
) -> None:
    """Converge a principal's home to what is declared for it.

    The declaration is what the agent *is* — its loop, its prompt, its skills,
    its settings. This writes the files directly (the operator group reaches
    every home) and asks fleetixd only for what needs root: creating the
    principal if it is new, and restarting it so the change takes.

    Nothing is deleted. A declaration says what an agent should have, not
    everything it may have — the agent writes its own state into the same home.
    """
    config = _config()
    registry = _registry(config)
    try:
        spec = declare.load(config, name)
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    home = provision.home_of(name)
    person = registry.get(name)
    exists = person is not None
    resecret = exists and declare.secrets_differ(spec, person.credentials)
    # Diff even when the principal is new: the home does not exist yet, so every
    # declared file reads as a create, and the plan says what it will actually
    # become rather than only that it will exist.
    changes = declare.diff(spec, home)

    if plan:
        console.print(f"[bold]fleetix apply {name}[/bold] would:")
        console.print(declare.plan_text(spec, changes, provisioning=not exists,
                                        resecret=resecret))
        return

    if not exists:
        _privileged({
            "verb": "provision", "name": name, "description": spec.description,
            "principal_id": spec.principal_id, "restart_sec": spec.restart_sec,
            "secrets": spec.secrets,
        }, lambda: {"ok": True})
        changes = declare.diff(spec, home)

    if resecret:
        _privileged({"verb": "secrets", "name": name, "secrets": spec.secrets},
                    lambda: {"ok": True})
        _say(f"granted {', '.join(spec.secrets)}")

    if not changes:
        if resecret:
            _privileged({"verb": "restart", "name": name}, lambda: {"ok": True})
            console.print(f"\n[green]{name}: credentials updated, restarted.[/green]")
        else:
            console.print(f"{name}: already matches its declaration")
        return

    try:
        declare.converge(spec, home, changes)
    except OSError as exc:
        console.print(f"[red]cannot write into {home}: {exc}[/red]")
        console.print(f"[dim]reaching a home needs {config.ops_group}; a group "
                      "joined in this session applies at the next login[/dim]")
        raise typer.Exit(1)
    for change in changes:
        _say(str(change))
    _privileged({"verb": "restart", "name": name}, lambda: {"ok": True})
    console.print(f"\n[green]{name}: {len(changes)} change(s), restarted.[/green]")


@app.command()
def describe(
    name: str,
    description: str = typer.Argument(..., help="one line: what this principal is for"),
) -> None:
    """Say what a principal is for. `ls` prints it.

    Without one the roster says an agent is alive and nothing about why it
    exists — which is how a fleet ends up with principals nobody can account for.
    `notes` is the longer story; this is the line that fits in a column.
    """
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)

    def direct() -> dict:
        registry.update(person.name, description=description)
        return {"ok": True}

    _privileged({"verb": "describe", "name": person.name,
                 "description": description}, direct)
    console.print(f"{person.name}: {description}")


@app.command()
def rename(name: str, to: str) -> None:
    """Rename a principal. Its uid does not move.

    Same identity, same uid, same row — only the label changes, so
    `journalctl _UID=` stays continuous and still means the same actor.
    Retiring and re-provisioning would split one actor across two numbers,
    which is what the uid policy exists to prevent.

    The agent is stopped for it: a home cannot be moved out from under a
    running process.
    """
    config = _config()
    registry = _registry(config)
    person = _principal_or_exit(registry, name)

    def direct() -> dict:
        renamed = provision.rename(config, registry, person.name, to, emit=_say)
        return {"ok": True, "uid": renamed.uid}

    reply = _privileged({"verb": "rename", "name": person.name, "to": to}, direct)
    console.print(f"\n[green]{name} is now {to}, still uid {reply.get('uid')}.[/green]")
    console.print("[dim]Its declaration, and anything naming /home/" + name +
                  ", are yours to update.[/dim]")


@app.command("rewrite-home")
def rewrite_home(
    names: list[str] = typer.Argument(None, help="principals; every active one if none"),
) -> None:
    """Give an older principal its own group and let operators reach its home.

    Homes made before the operator group existed are reachable only by their
    principal, so every operation on them needs sudo. This is the repair. It
    changes who may reach *into* the home and nothing inside it — the credential
    files keep their own modes, which is what keeps them private.
    """
    config = _config()
    registry = _registry(config)
    people = ([_principal_or_exit(registry, n) for n in names] if names
              else registry.principals(include_retired=False))
    for person in people:
        provision.rewrite_home(config, person.name, _say)


@app.command("rewrite-unit")
def rewrite_unit(
    names: list[str] = typer.Argument(None, help="principals; every active one if none"),
) -> None:
    """Replace a principal's unit with the one fleetix writes today.

    The unit is fleetix's file, unlike `~/agent`. `doctor` says when one has
    drifted from what fleetix promises; this is the repair, and the agent keeps
    running through it.
    """
    config = _config()
    registry = _registry(config)
    people = ([_principal_or_exit(registry, n) for n in names] if names
              else registry.principals(include_retired=False))
    for person in people:
        provision.rewrite_unit(config, person.name, _say)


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

    # Run under sudo, `Path.home()` is root's. Writing settings there would mean
    # the operator's own fleetix never sees them, and root's dotfiles accumulate
    # config nobody looks at. The machine file is the right home for a setup step.
    if os.geteuid() == 0 and "SUDO_USER" in os.environ:
        machine = paths.machine_config_file()
        sysops.sudo("install", "-d", "-o", "root", "-g", "root", "-m", "0755",
                    str(machine.parent))
        if machine.exists():
            _say(f"settings already at {machine}")
        else:
            sysops.write_privileged(machine, DEFAULT_CONFIG.format(registry=registry_path),
                                    "root:root", "0644")
            _say(f"wrote {machine}")
        config_file = machine
    else:
        paths.user_config_dir().mkdir(parents=True, exist_ok=True)
        config_file = paths.user_config_file()
        if config_file.exists():
            _say(f"settings already at {config_file}")
        else:
            config_file.write_text(DEFAULT_CONFIG.format(registry=registry_path))
            _say(f"wrote {config_file}")

    provision.ensure_shared_dir(load(), _say)
    provision.ensure_ops(load(), _say)

    console.print("\n[green]fleetix is set up.[/green] "
                  "The repo holds code; the fleet lives on the box.")
    console.print(f"  registry  {registry_path}")
    console.print(f"  settings  {config_file}")
    console.print(f"  operators {load().ops_group} — `usermod -a -G "
                  f"{load().ops_group} <you>`, then log in again")


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
