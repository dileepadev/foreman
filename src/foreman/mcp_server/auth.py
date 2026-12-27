"""This server as an OAuth 2.1 resource server. It checks tokens and never issues one.

A caller's token stops here. The connectors have credentials of their own, and nothing in
this module or below it hands the token on: see ``docs/mcp.md`` section 8.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from foreman.core.errors import ForemanError
from foreman.governance.audit import AuditLog
from foreman.models.tenancy import Principal, Scope
from foreman.security.rbac import ROLES
from foreman.security.tokens import InvalidToken, TokenValidator

__all__ = ["WELL_KNOWN", "Challenge", "ResourceServer", "well_known_path"]

WELL_KNOWN = "/.well-known/oauth-protected-resource"


def well_known_path(resource_url: str) -> str:
    """Where a client looks for the metadata of a resource that has a path of its own."""
    return WELL_KNOWN + urlsplit(resource_url).path.rstrip("/")


class Challenge(ForemanError):  # noqa: N818
    """Not without a better token. ``header`` tells the client where to get one."""

    def __init__(self, status: int, message: str, header: str) -> None:
        super().__init__(message)
        self.status = status
        self.header = header


class ResourceServer:
    def __init__(
        self, *, resource_url: str, validator: TokenValidator, audit: AuditLog | None = None
    ) -> None:
        if validator.audience != resource_url:
            # Checked here, because nothing would look wrong if it were not so.
            raise ValueError("tokens for this server must name it as their audience")
        self._url = resource_url
        self._validator = validator
        self._audit = audit

    @property
    def metadata(self) -> dict[str, Any]:
        """Protected Resource Metadata: who issues tokens for this, and for what."""
        return {
            "resource": self._url,
            "authorization_servers": [self._validator.issuer],
            "scopes_supported": sorted(Scope),
            "bearer_methods_supported": ["header"],
            "resource_name": "Foreman",
        }

    def _header(self, *, scope: str, error: str = "") -> str:
        parts = urlsplit(self._url)
        metadata = f"{parts.scheme}://{parts.netloc}{well_known_path(self._url)}"
        fields = {"error": error, "resource_metadata": metadata, "scope": scope}
        return "Bearer " + ", ".join(f'{k}="{v}"' for k, v in fields.items() if v)

    async def authenticate(self, authorization: str | None) -> Principal:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.casefold() != "bearer" or not token:
            raise Challenge(401, "a token is needed", self._header(scope=Scope.READ_ORDERS))
        try:
            return await self._validator.validate(token.strip())
        except InvalidToken as exc:
            if self._audit is not None:
                await self._audit.arecord(
                    tenant_id="*",
                    principal="unknown",
                    action="mcp:authenticate",
                    decision="denied",
                    reason=exc.reason,
                )
            header = self._header(scope=Scope.READ_ORDERS, error="invalid_token")
            raise Challenge(401, "the token was not accepted", header) from exc

    async def check_scope(self, caller: Principal, needed: Scope | None) -> None:
        """Ask for a wider token, when a wider token would help.

        A role that may never do this gets the ordinary refusal at dispatch. Sending it
        back for another token would only send it round in circles.
        """
        granted = caller.granted_scopes
        if needed is None or granted is None or needed in granted:
            return
        role = ROLES.get(caller.role)
        if role is None or needed not in role.scopes:
            return
        if self._audit is not None:
            await self._audit.arecord(
                tenant_id=caller.tenant_id,
                principal=caller.principal_id,
                action="mcp:scope",
                decision="denied",
                reason=f"the token lacks {needed}",
            )
        wanted = " ".join(sorted({*granted, needed}))
        raise Challenge(
            403, f"this needs {needed}", self._header(scope=wanted, error="insufficient_scope")
        )
