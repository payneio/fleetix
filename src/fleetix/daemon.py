"""`fleetixd` — the privileged half of operating a fleet.

A principal's unit sets `NoNewPrivileges`, so sudo, setuid and file capabilities
cannot take effect from one. An agent that manages the fleet therefore cannot
*become* privileged; it can only ask something that already is. This is that
something.

It does only what is irreducibly root, and deliberately not one thing more:

* the account lifecycle, because creating a uid is a capability and not a file
  permission — no group can express it;
* resolving secret *names* into the principal's own `0600` credential file, so a
  caller can furnish a credentialed agent while holding no credential;
* unit control, because starting another user's manager means being them.

**No verb takes a command, and no verb knows what a harness is.** Furnishing an
agent — its prompt, its skills, its tools, installing its runtime — is file work
that an operator does directly through the home ACL, and setup that needs to run
*as* the principal goes in `~/agent`, which the unit already runs as it. Keeping
that out of here is what stops this file growing an opinion every time a new
assistant appears.

One request per connection, JSON in and JSON out. `SO_PEERCRED` says which uid
asked — attested by the kernel rather than claimed — and a request naming the
caller's own principal is refused, so an agent cannot widen its own grant.
"""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import sys
import uuid
from fnmatch import fnmatch
from dataclasses import dataclass
from typing import Any

from fleetix import provision, sysops
from fleetix.config import Config, load as load_config, parse_secret
from fleetix.registry import PolicyError, Registry

#: A principal's name is a unix account name, a home directory, a journal
#: subject and a group. Keep it to what all four accept without quoting.
# `\Z`, not `$`: `$` also matches before a trailing newline, so "sentry\n"
# would pass — and the name is written into a unit file and a group name.
NAME = re.compile(r"\A[a-z][a-z0-9-]{1,30}\Z")
#: Secret specs arrive as names — `VAR` or `VAR=SECRET` — never as values.
SECRET = re.compile(r"\A[A-Z][A-Z0-9_]*(=[A-Z][A-Z0-9_]*)?\Z")
MAX_REQUEST = 64 * 1024
MAX_DESCRIPTION = 200


class Refused(Exception):
    """The request will not be served, and why."""


@dataclass
class Caller:
    pid: int
    uid: int
    gid: int


def peer(sock: socket.socket) -> Caller:
    """Who is on the other end, from the kernel."""
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    return Caller(pid, uid, gid)


# ----------------------------------------------------------------- validation


def _name(request: dict) -> str:
    name = request.get("name")
    if not isinstance(name, str) or not NAME.match(name):
        raise Refused("invalid name")
    return name


def _secrets(request: dict, config: Config | None = None) -> list[tuple[str, str]]:
    specs = request.get("secrets") or []
    if not isinstance(specs, list) or len(specs) > 32:
        raise Refused("invalid secrets")
    out = []
    for spec in specs:
        if not isinstance(spec, str) or not SECRET.match(spec):
            # The shape matters as much as the characters: a value here would be
            # a credential travelling through a socket that promises never to
            # carry one.
            raise Refused(f"invalid secret spec: names only, got {spec!r}")
        variable, secret = parse_secret(spec)
        if config is not None and not any(
            fnmatch(secret, allowed) for allowed in config.secret_allow
        ):
            # Otherwise "may furnish an agent" quietly means "may read any secret
            # on the box", because an agent can be told to print its own.
            raise Refused(
                f"{secret} matches none of {', '.join(config.secret_allow)} — "
                "fleetixd resolves secrets minted for agents, and any shared one "
                "an agent may hold has to be named in secret_allow first"
            )
        out.append((variable, secret))
    return out


def _description(request: dict) -> str | None:
    text = request.get("description")
    if text is None:
        return None
    if not isinstance(text, str) or "\n" in text or len(text) > MAX_DESCRIPTION:
        raise Refused("invalid description")
    return text


def _principal_id(request: dict) -> str | None:
    value = request.get("principal_id")
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise Refused("invalid principal_id") from None


def _not_the_caller(name: str, caller: Caller) -> None:
    """A principal may not operate on itself.

    Anything else and an agent could widen its own credentials, re-arm its own
    loop, or un-retire itself — changes to what an actor *is* would be made by
    that actor, with nobody else in the record. Its own changes go through an
    operator, which is the same reason a person does not approve their own
    promotion.
    """
    own = sysops.uid_of(name)
    if own is not None and own == caller.uid:
        raise Refused("a principal may not operate on itself")


# --------------------------------------------------------------------- verbs


def _unit(name: str, verb: str, now: bool = False) -> dict[str, Any]:
    args = ["systemctl", "--user", verb] + (["--now"] if now else []) + [provision.UNIT]
    result = sysops.as_user(name, *args)
    if not result.ok:
        raise Refused(result.err.strip() or result.out.strip() or f"{verb} failed")
    return {"ok": True, "name": name, "verb": verb}


def serve(request: dict, caller: Caller, config: Config) -> dict[str, Any]:
    verb = request.get("verb")
    if verb not in ("provision", "secrets", "pause", "resume", "restart", "retire",
                    "purge", "doctor", "describe", "rename"):
        raise Refused("unknown verb")

    if verb == "doctor":
        # Read-only, and the whole fleet rather than one principal — doctor's
        # discipline is that it never reports a check it could not make, which
        # is exactly what it cannot honour from an unprivileged caller.
        from fleetix import doctor as doctor_mod
        registry = Registry.load(config.registry_path)
        return {"ok": True, "checks": [
            {"name": c.name, "state": c.state, "detail": c.detail}
            for c in doctor_mod.run(config, registry)
        ]}

    name = _name(request)
    _not_the_caller(name, caller)
    registry = Registry.load(config.registry_path)
    said: list[str] = []

    if verb == "provision":
        worker = provision.Provisioner(
            config=config, registry=registry, name=name,
            secrets=_secrets(request, config),
            principal_id=_principal_id(request),
            description=_description(request),
            notes=None,
            restart_sec=request.get("restart_sec"),
            scratch=bool(request.get("scratch")),
            emit=said.append,
        )
        person = worker.run()
        return {"ok": True, "name": name, "uid": person.uid, "said": said}

    if verb == "secrets":
        person = registry.get(name)
        if person is None:
            raise Refused(f"no such principal: {name}")
        pairs = _secrets(request, config)
        values = {var: config.secret(secret) for var, secret in pairs}
        home = provision.home_of(name)
        sysops.write_privileged(
            home / ".config/fleet/env",
            "".join(f"{key}={value}\n" for key, value in values.items()),
            f"{name}:{provision.own_group(name)}", "0600",
        )
        registry.update(name, credentials=[provision.spec(v, s) for v, s in pairs])
        return {"ok": True, "name": name, "credentials": sorted(values)}

    if verb == "describe":
        if registry.get(name) is None:
            raise Refused(f"no such principal: {name}")
        registry.update(name, description=_description(request))
        return {"ok": True, "name": name, "description": _description(request)}

    if verb == "rename":
        to = request.get("to")
        if not isinstance(to, str) or not NAME.match(to):
            raise Refused("invalid new name")
        renamed = provision.rename(config, registry, name, to, emit=said.append)
        return {"ok": True, "name": to, "was": name, "uid": renamed.uid, "said": said}

    if verb == "retire":
        retired = provision.retire(
            config, registry, name,
            purge_home=bool(request.get("purge_home")), emit=said.append,
        )
        return {"ok": True, "name": name, "valid_to": str(retired.valid_to), "said": said}

    if verb == "purge":
        chown_to = request.get("chown_to")
        if chown_to is not None and (not isinstance(chown_to, str)
                                     or not re.fullmatch(r"[a-z_][a-z0-9_-]*(:[a-z_][a-z0-9_-]*)?",
                                                         chown_to)):
            raise Refused("invalid chown_to")
        purged = provision.purge(
            config, registry, name, leftovers=str(request.get("leftovers") or "refuse"),
            chown_to=chown_to, emit=said.append,
        )
        return {"ok": True, "name": name, "purged": str(purged.purged), "said": said}

    if registry.get(name) is None:
        raise Refused(f"no such principal: {name}")
    return _unit(name, {"pause": "disable", "resume": "enable", "restart": "restart"}[verb],
                 now=verb in ("pause", "resume"))


# ------------------------------------------------------------------ the loop


def serve_one(sock: socket.socket) -> int:
    """One request, one reply, then the connection closes.

    Every outcome is logged to the journal with the uid that asked, because the
    record of who changed a principal is worth more than the reply, which nobody
    may be reading.
    """
    config = load_config()
    caller = peer(sock)
    request: dict = {}
    try:
        raw = sock.recv(MAX_REQUEST)
        request = json.loads(raw.decode("utf-8"))
        if not isinstance(request, dict):
            raise Refused("expected an object")
        reply = serve(request, caller, config)
        print(f"uid={caller.uid} {request.get('verb')} {request.get('name')} ok",
              file=sys.stderr)
    except Refused as exc:
        reply = {"ok": False, "error": str(exc)}
        print(f"uid={caller.uid} {request.get('verb')} {request.get('name')} "
              f"refused: {exc}", file=sys.stderr)
    except (json.JSONDecodeError, UnicodeDecodeError):
        reply = {"ok": False, "error": "malformed request"}
        print(f"uid={caller.uid} malformed request", file=sys.stderr)
    except (PolicyError, sysops.Denied) as exc:
        reply = {"ok": False, "error": str(exc)}
        print(f"uid={caller.uid} {request.get('verb')} {request.get('name')} "
              f"failed: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        # Anything unexpected still gets an answer. Without this the connection
        # closes silently and the caller sees "closed without replying", which
        # says nothing about what went wrong and sends them to the journal to
        # find out — for a fault that is usually theirs to fix, like a
        # secret_command that is not on this daemon's deliberately fixed PATH.
        reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(f"uid={caller.uid} {request.get('verb')} {request.get('name')} "
              f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
    sock.sendall((json.dumps(reply) + "\n").encode("utf-8"))
    return 0 if reply.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] != ["serve-one"]:
        print("usage: fleetixd serve-one   (started by fleetixd.socket)", file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        print("fleetixd must run as root; it exists to do what the caller cannot",
              file=sys.stderr)
        return 2
    with socket.socket(fileno=0) as sock:
        return serve_one(sock)


if __name__ == "__main__":
    raise SystemExit(main())
