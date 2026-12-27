"""Who is asking, and what they may do.

Holding a role is not the same as being allowed to act. These types describe
authority; ``security/rbac.py`` decides, at dispatch.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from foreman.core.types import Money

__all__ = ["Principal", "Role", "Scope", "Tenant"]


class Scope(StrEnum):
    READ_ORDERS = "read:orders"
    READ_SUPPLIERS = "read:suppliers"
    READ_CONTRACTS = "read:contracts"
    READ_LOGISTICS = "read:logistics"
    WRITE_ORDERS = "write:orders"
    WRITE_ESCALATIONS = "write:escalations"

    @property
    def is_write(self) -> bool:
        return self.value.startswith("write:")


class Tenant(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    name: str


class Role(BaseModel):
    """A named bundle of scopes with two monetary limits.

    ``max_write_value`` is hard: nothing in-band overrides it.
    ``requires_human_above`` is soft: the action is prepared and a person decides.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    scopes: frozenset[Scope]
    max_write_value: Money = Field(ge=0)
    requires_human_above: Money | None = None


class Principal(BaseModel):
    """An authenticated identity. ``kind`` separates people from software."""

    model_config = ConfigDict(frozen=True)

    principal_id: str
    tenant_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    role: str
    kind: Literal["user", "service", "agent"] = "user"
    #: Narrows the role, never widens it. ``None`` means the whole role.
    granted_scopes: frozenset[Scope] | None = None
    #: Suppliers this caller may see. ``None`` means every supplier in the tenant.
    supplier_ids: frozenset[str] | None = None
