"""Converging a home to what is declared for it."""


from fleetix import declare, sysops
from fleetix.config import Config
from fleetix.declare import Change, Spec


def _spec(tmp_path, files: dict) -> Spec:
    root = tmp_path / "declared" / "sentry"
    (root / "home").mkdir(parents=True)
    for path, text in files.items():
        target = root / "home" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return Spec(name="sentry", root=root)


def test_load_reads_names_not_values(tmp_path):
    root = tmp_path / "sentry"
    (root / "home").mkdir(parents=True)
    (root / "principal.toml").write_text(
        'description = "Watches CI"\n'
        'principal_id = "7e1f8dc0-3cb0-468a-9633-f422a04237f8"\n'
        'secrets = ["ANTHROPIC_API_KEY=AGENT_SENTRY_KEY"]\n'
    )
    config = Config(declared_dir=tmp_path)
    spec = declare.load(config, "sentry")
    assert spec.description == "Watches CI"
    assert spec.secrets == ["ANTHROPIC_API_KEY=AGENT_SENTRY_KEY"]


def test_diff_names_what_is_missing_and_what_differs(tmp_path, monkeypatch):
    spec = _spec(tmp_path, {"agent": "#!/bin/sh\nloop\n", "SYSTEM.md": "be useful\n"})
    home = tmp_path / "home"
    (home).mkdir()
    (home / "SYSTEM.md").write_text("be different\n")
    monkeypatch.setattr(sysops, "read_privileged",
                        lambda p, max_bytes=4096: p.read_text() if p.is_file() else None)
    assert sorted(declare.diff(spec, home), key=lambda c: c.path) == [
        Change("SYSTEM.md", "replace"), Change("agent", "create"),
    ]


def test_an_unchanged_home_needs_nothing(tmp_path, monkeypatch):
    spec = _spec(tmp_path, {"SYSTEM.md": "same\n"})
    home = tmp_path / "home"
    home.mkdir()
    (home / "SYSTEM.md").write_text("same\n")
    monkeypatch.setattr(sysops, "read_privileged",
                        lambda p, max_bytes=4096: p.read_text() if p.is_file() else None)
    assert declare.diff(spec, home) == []


def test_credentials_are_never_converged(tmp_path, monkeypatch):
    """A declaration that names the credential file must not be able to write it:
    those are fleetixd's, resolved from names, and the docket one the agent buys
    for itself. Declaring them would be a way to put a value in git."""
    spec = _spec(tmp_path, {
        ".config/fleet/env": "TOKEN=sk-leak\n",
        ".docket/credential": "dk_leak\n",
        "workspaces/scratch": "x\n",
        "SYSTEM.md": "fine\n",
    })
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sysops, "read_privileged", lambda p, max_bytes=4096: None)
    assert [c.path for c in declare.diff(spec, home)] == ["SYSTEM.md"]


def test_converge_makes_the_loop_executable(tmp_path, monkeypatch):
    spec = _spec(tmp_path, {"agent": "#!/bin/sh\n", "SYSTEM.md": "x\n"})
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sysops, "read_privileged", lambda p, max_bytes=4096: None)
    changes = declare.diff(spec, home)
    declare.converge(spec, home, changes)
    assert (home / "agent").stat().st_mode & 0o777 == declare.AGENT_MODE
    assert (home / "SYSTEM.md").stat().st_mode & 0o777 == declare.FILE_MODE
    assert (home / "agent").read_text() == "#!/bin/sh\n"


def test_a_declared_executable_stays_executable(tmp_path, monkeypatch):
    """A harness or tool declared under ~/.local/bin is useless written 0660."""
    spec = _spec(tmp_path, {".local/bin/tool": "#!/bin/sh\n", "notes.md": "x\n"})
    (spec.home / ".local/bin/tool").chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sysops, "read_privileged", lambda p, max_bytes=4096: None)
    declare.converge(spec, home, declare.diff(spec, home))
    assert (home / ".local/bin/tool").stat().st_mode & 0o777 == declare.EXEC_MODE
    assert (home / "notes.md").stat().st_mode & 0o777 == declare.FILE_MODE


def test_same_bytes_without_the_execute_bit_is_a_change(tmp_path, monkeypatch):
    spec = _spec(tmp_path, {"bin/tool": "#!/bin/sh\n"})
    (spec.home / "bin/tool").chmod(0o755)
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    (home / "bin/tool").write_text("#!/bin/sh\n")
    (home / "bin/tool").chmod(0o644)
    monkeypatch.setattr(sysops, "read_privileged",
                        lambda p, max_bytes=4096: p.read_text() if p.is_file() else None)
    monkeypatch.setattr(sysops, "stat_privileged",
                        lambda p: (oct(p.stat().st_mode & 0o777)[2:], "x", "x") if p.exists() else None)
    assert declare.diff(spec, home) == [Change("bin/tool", "replace")]
    (home / "bin/tool").chmod(0o755)
    assert declare.diff(spec, home) == []


def test_a_privileged_read_keeps_the_trailing_newline(tmp_path, monkeypatch):
    """A file only sudo can read must compare equal to an identical declaration;
    a stripped read made every apply replace it and restart the agent."""
    import subprocess

    f = tmp_path / "agent"
    f.write_text("#!/bin/sh\nloop\n")
    monkeypatch.setattr(sysops.os, "access", lambda p, mode: False)
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(
        args, 0, stdout=f.read_text(), stderr=""))
    assert sysops.read_privileged(f, max_bytes=1 << 20) == "#!/bin/sh\nloop\n"


def test_nothing_is_ever_deleted(tmp_path, monkeypatch):
    """The agent writes its own state into the same home; an apply that removed
    what it did not mention would eat that."""
    spec = _spec(tmp_path, {"SYSTEM.md": "x\n"})
    home = tmp_path / "home"
    home.mkdir()
    (home / "notes-it-wrote").write_text("mine\n")
    monkeypatch.setattr(sysops, "read_privileged",
                        lambda p, max_bytes=4096: p.read_text() if p.is_file() else None)
    declare.converge(spec, home, declare.diff(spec, home))
    assert (home / "notes-it-wrote").exists()


def test_declared_files_skips_what_is_never_converged(tmp_path):
    spec = _spec(tmp_path, {"agent": "x", ".config/agent/env": "A=1\n",
                            ".config/fleet/env": "SECRET=no\n", ".docket/credential": "no"})
    assert [str(p) for p in declare.declared_files(spec)] == [".config/agent/env", "agent"]
