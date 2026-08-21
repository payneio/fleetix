"""Reading the register, as the operator.

Fleetix does not depend on docket — a principal with no docket is still a
principal, it just has nothing to answer. So every call here degrades: an
unreachable register makes `fleetix ls` print a dash, never an error. An
inspection command that fails because a service is down tells you less than one
that says so in a column.

The operator reads docket over TCP with the owner bearer token. Principals reach
it over the unix socket and present nothing at all, which is the point of
`docs/contract.md` — but the operator is not a principal and has no uid docket
knows.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from fleetix.config import Config


@dataclass
class Docket:
    config: Config
    _token: str | None = None
    _failed: bool = False

    def token(self) -> str | None:
        if self._token is None and not self._failed:
            try:
                self._token = self.config.secret(self.config.docket_token_secret)
            except RuntimeError:
                self._failed = True
        return self._token

    def _get(self, path: str, **params) -> list | dict | None:
        token = self.token()
        if token is None:
            return None
        try:
            response = httpx.get(
                f"{self.config.docket_url}{path}",
                params=params or None,
                headers={"Authorization": f"Bearer {token}"},
                timeout=5.0,
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        return response.json()

    def reachable(self) -> bool:
        try:
            return httpx.get(f"{self.config.docket_url}/health", timeout=2.0).status_code == 200
        except httpx.HTTPError:
            return False

    def identities(self) -> list[dict] | None:
        """uid -> party, as docket has it. The join key with the registry."""
        result = self._get("/identities")
        return result if isinstance(result, list) else None

    def party_of(self, uid: int) -> str | None:
        for row in self.identities() or []:
            if row.get("uid") == uid and not row.get("revoked_at"):
                return row.get("party")
        return None

    def entries(self, party: str, open_only: bool = True) -> list[dict] | None:
        result = self._get("/entries", party=party, open_only=open_only)
        return result if isinstance(result, list) else None

    @staticmethod
    def inbox(entries: list[dict] | None, party: str) -> list[dict]:
        """The entries offered *to* this party.

        Roles are computed against whoever asked, and the operator is not a party
        to its agents' entries — so `your_role` in the response is about payne,
        not about the principal. Read `delegate` instead.
        """
        return [e for e in (entries or []) if e.get("delegate") == party]

    @classmethod
    def counts(cls, entries: list[dict] | None, party: str) -> tuple[int, int]:
        """(offered, accepted) in this party's inbox."""
        mine = cls.inbox(entries, party)
        return (
            sum(1 for e in mine if e.get("state") == "offered"),
            sum(1 for e in mine if e.get("state") == "accepted"),
        )
