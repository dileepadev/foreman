"""Four ways to authenticate, one per connector.

Each strategy answers two questions: which headers prove who we are, and what to
do when the server says they no longer do.
"""

from __future__ import annotations

from foreman.connectors.auth.api_key import ApiKeyAuth
from foreman.connectors.auth.base import AuthStrategy
from foreman.connectors.auth.oauth import ClientCredentialsAuth
from foreman.connectors.auth.refresh import RefreshingAuth
from foreman.connectors.auth.service_account import ServiceAccountAuth

__all__ = [
    "ApiKeyAuth",
    "AuthStrategy",
    "ClientCredentialsAuth",
    "RefreshingAuth",
    "ServiceAccountAuth",
]
