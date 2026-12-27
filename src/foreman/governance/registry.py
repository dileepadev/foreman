"""Which model, prompt and policy versions were in force for each run.

Without this, "why did it decide that in March" has no answer.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from foreman import __version__
from foreman.core.jsonsafe import loads
from foreman.models.agent_state import ModelUse
from foreman.utils.clock import Clock, SystemClock
from foreman.utils.sqlite import Database

__all__ = ["GovernanceRegistry", "RunManifest"]


class RunManifest(BaseModel):
    run_id: str
    tenant_id: str
    runtime: str
    code_version: str = __version__
    policy_version: int | None = None
    trace_schema: str = ""
    models: list[ModelUse] = []
    recorded_at: datetime


class GovernanceRegistry:
    def __init__(self, db: Database | None = None, clock: Clock | None = None) -> None:
        self._db = db or Database()
        self._clock = clock or SystemClock()
        self._db.script(
            "CREATE TABLE IF NOT EXISTS run_manifests"
            " (run_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, body TEXT NOT NULL)"
        )

    async def record(
        self,
        *,
        run_id: str,
        tenant_id: str,
        runtime: str,
        policy_version: int | None,
        trace_schema: str,
        models: list[ModelUse],
    ) -> RunManifest:
        """Add to a run's manifest. A resumed run may use other models, and both count."""
        earlier = await self.get(tenant_id, run_id)
        uses = list(dict.fromkeys([*(earlier.models if earlier else []), *models]))
        manifest = RunManifest(
            run_id=run_id,
            tenant_id=tenant_id,
            runtime=runtime,
            policy_version=policy_version,
            trace_schema=trace_schema,
            models=uses,
            recorded_at=self._clock.now(),
        )
        await self._db.aexecute(
            "INSERT OR REPLACE INTO run_manifests VALUES (?, ?, ?)",
            (run_id, tenant_id, manifest.model_dump_json()),
        )
        return manifest

    async def get(self, tenant_id: str, run_id: str) -> RunManifest | None:
        rows = await self._db.aquery(
            "SELECT body FROM run_manifests WHERE run_id = ? AND tenant_id = ?", (run_id, tenant_id)
        )
        return RunManifest.model_validate(loads(rows[0][0])) if rows else None
