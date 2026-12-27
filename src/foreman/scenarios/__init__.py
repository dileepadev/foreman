"""The shared vocabulary of the project: one catalogue, used everywhere.

The command line, the golden suite, the tests and the documentation all name the
same scenarios. Nothing in this package is needed to run Foreman against real
systems; it is what lets it be tried without any.
"""

from __future__ import annotations

from foreman.scenarios.catalogue import (
    DOCUMENTS,
    SCENARIOS,
    Expected,
    Scenario,
    all_worlds,
    many_orders,
)

__all__ = ["DOCUMENTS", "SCENARIOS", "Expected", "Scenario", "all_worlds", "many_orders"]
