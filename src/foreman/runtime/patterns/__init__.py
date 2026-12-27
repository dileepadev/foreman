"""Four ways for one agent to think, behind one interface, so they can be compared.

``docs/agent-architecture.md`` section 6 says what each is good for, and
``foreman bench patterns`` measures it.
"""

from __future__ import annotations

from foreman.runtime.patterns.base import Pattern
from foreman.runtime.patterns.plan_execute import PlanExecute
from foreman.runtime.patterns.react import ReAct
from foreman.runtime.patterns.reflect import Reflect
from foreman.runtime.patterns.route import Route

__all__ = ["PATTERNS", "Pattern", "PlanExecute", "ReAct", "Reflect", "Route"]

#: By name. Some keep notes about a run while it lasts, so each runtime makes its own.
PATTERNS: dict[str, type[Pattern]] = {p.name: p for p in (ReAct, PlanExecute, Reflect, Route)}
