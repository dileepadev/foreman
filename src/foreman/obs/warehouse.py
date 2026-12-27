"""Traces answer what happened in one run. This answers what is happening across them.

DuckDB over Parquet files, in three layers. Bronze is the spans as they arrived and is
only ever added to, or erased from by request. Silver is worked out from bronze, so a
change to the trace format means a new transformation and not a lost history. Gold is
what reports read.

See ``docs/observability.md`` section 4.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from foreman.core.errors import PermanentError
from foreman.core.jsonsafe import canonical_dumps
from foreman.models.labels import Label
from foreman.obs.tracing import JsonlSink, Span
from foreman.utils.text import mentions

__all__ = ["Warehouse"]

_BRONZE = {
    "spans": """
        tenant_id VARCHAR, run_id VARCHAR, span_id VARCHAR, parent_span_id VARCHAR, kind VARCHAR,
        name VARCHAR, started_at TIMESTAMPTZ, duration_ms BIGINT, status VARCHAR,
        attributes VARCHAR, trace_schema_version VARCHAR""",
    "labels": """
        tenant_id VARCHAR, run_id VARCHAR, line_id VARCHAR, source VARCHAR, needs_human BOOLEAN,
        correct BOOLEAN, labelled_by VARCHAR, note VARCHAR, labelled_at TIMESTAMPTZ""",
}

# ``->>`` binds more loosely than ``=`` in DuckDB, so every use of it is in brackets.
#: Read from the root span of the run itself. A later ``resume`` is a second root.
_SILVER = {
    "runs": """
        WITH roots AS (
            SELECT *, row_number() OVER (PARTITION BY tenant_id, run_id ORDER BY started_at) AS n
            FROM spans WHERE kind = 'RUN' AND name NOT IN ('resume', 'recover')
        ), calls AS (
            SELECT tenant_id, run_id,
                count(*) FILTER (kind = 'LLM_CALL') AS model_calls,
                sum((attributes->>'$.input_tokens')::BIGINT) AS input_tokens,
                sum((attributes->>'$.output_tokens')::BIGINT) AS output_tokens,
                sum((attributes->>'$.cached_tokens')::BIGINT) AS cached_tokens,
                count(*) FILTER ((attributes->>'$.tier') = 'SMALL') AS small_calls,
                count(*) FILTER ((attributes->>'$.cache_hit') IS NOT NULL) AS cached_calls,
                arg_max((attributes->>'$.model'), (attributes->>'$.output_tokens')::BIGINT) AS model
            FROM spans WHERE kind = 'LLM_CALL' GROUP BY ALL
        ), people AS (
            SELECT tenant_id, run_id, count(*) AS decisions
            FROM spans WHERE kind = 'RUN' AND name = 'resume' GROUP BY ALL
        )
        SELECT r.tenant_id, r.run_id, r.name AS scenario,
            coalesce((r.attributes->>'$.mode'), 'live') AS mode,
            (r.attributes->>'$.runtime') AS runtime, r.started_at, r.duration_ms,
            (r.attributes->>'$.status') AS status, (r.attributes->>'$.stop_reason') AS stop_reason,
            (r.attributes->>'$.supplier_id') AS supplier_id,
            ((r.attributes->>'$.order_value'))::DECIMAL(18, 4) AS order_value,
            ((r.attributes->>'$.steps'))::INTEGER AS steps,
            coalesce(((r.attributes->>'$.tokens'))::BIGINT, 0) AS tokens,
            coalesce(((r.attributes->>'$.cost_cents'))::DECIMAL(18, 6), 0) AS cost_cents,
            coalesce(c.model, 'none') AS model, coalesce(c.model_calls, 0) AS model_calls,
            coalesce(c.input_tokens, 0) AS input_tokens,
            coalesce(c.output_tokens, 0) AS output_tokens,
            coalesce(c.cached_tokens, 0) AS cached_tokens,
            coalesce(c.small_calls, 0) AS small_calls, coalesce(c.cached_calls, 0) AS cached_calls,
            coalesce(p.decisions, 0) AS human_decisions
        FROM roots r LEFT JOIN calls c USING (tenant_id, run_id)
        LEFT JOIN people p USING (tenant_id, run_id)
        WHERE r.n = 1 AND (r.attributes->>'$.status') IS NOT NULL""",
    "tool_calls": """
        SELECT s.tenant_id, s.run_id, s.span_id, r.scenario, s.name AS tool, s.started_at,
            s.duration_ms, s.status = 'ok' AS ok, (s.attributes->>'$.error_kind') AS error_kind,
            coalesce(((s.attributes->>'$.mutates'))::BOOLEAN, false) AS mutates,
            coalesce(((s.attributes->>'$.replayed'))::BOOLEAN, false) AS replayed,
            (s.attributes->>'$.connector') AS connector
        FROM spans s JOIN silver_runs r USING (tenant_id, run_id)
        WHERE s.kind = 'TOOL_CALL' AND r.mode = 'live'""",
    "http_calls": """
        SELECT s.tenant_id, s.run_id, s.span_id, (s.attributes->>'$.connector') AS connector,
            s.started_at, s.duration_ms, s.status = 'ok' AS ok,
            coalesce(((s.attributes->>'$.retries'))::INTEGER, 0) AS retries
        FROM spans s JOIN silver_runs r USING (tenant_id, run_id)
        WHERE s.kind = 'CONNECTOR' AND r.mode = 'live'""",
    "decisions": """
        WITH said AS (
            SELECT tenant_id, run_id, (attributes->>'$.line_id') AS line_id, name AS rule,
                (attributes->>'$.outcome') AS outcome, started_at,
                row_number() OVER (
                    PARTITION BY tenant_id, run_id, (attributes->>'$.line_id')
                    ORDER BY started_at DESC, span_id
                ) AS n
            FROM spans WHERE kind = 'RULE_EVAL'
        ), ended AS (
            SELECT tenant_id, run_id, unnest(json_keys(attributes, '$.lines')) AS line_id,
                attributes FROM spans
            WHERE kind = 'RUN' AND (attributes->>'$.status') IS NOT NULL
                AND name NOT IN ('resume', 'recover')
        )
        SELECT e.tenant_id, e.run_id, r.scenario, e.line_id, d.rule, d.outcome, r.started_at,
            json_extract_string(e.attributes, '$.lines."' || e.line_id || '"') AS line_status
        FROM ended e JOIN silver_runs r USING (tenant_id, run_id)
        LEFT JOIN said d ON (d.tenant_id, d.run_id, d.line_id) = (e.tenant_id, e.run_id, e.line_id)
            AND d.n = 1
        WHERE r.mode = 'live'""",
    "guardrails": """
        SELECT s.tenant_id, s.run_id, s.span_id, s.name AS guardrail, s.started_at,
            (s.attributes->>'$.verdict') AS verdict, (s.attributes->>'$.rule') AS rule
        FROM spans s JOIN silver_runs r USING (tenant_id, run_id)
        WHERE s.kind = 'GUARDRAIL' AND r.mode = 'live'""",
    "labels": """
        SELECT * EXCLUDE n FROM (
            SELECT *, row_number() OVER (
                PARTITION BY tenant_id, run_id, line_id, source ORDER BY labelled_at DESC
            ) AS n FROM labels
        ) WHERE n = 1""",
}

_GOLD = {
    "kpis": """
        SELECT CAST(started_at AT TIME ZONE 'UTC' AS DATE) AS day, tenant_id, scenario, model,
            count(*) AS runs,
            count(*) FILTER (status = 'COMPLETED' AND human_decisions = 0) AS auto_resolved,
            count(*) FILTER (status = 'ESCALATED') AS escalated,
            count(*) FILTER (status = 'BLOCKED') AS blocked,
            count(*) FILTER (status IN ('FAILED', 'CANCELLED')) AS failed,
            sum(steps) AS steps, sum(input_tokens) AS input_tokens,
            sum(output_tokens) AS output_tokens, sum(cached_tokens) AS cached_tokens,
            sum(cost_cents) AS cost_cents, sum(duration_ms) AS duration_ms
        FROM silver_runs WHERE mode = 'live' GROUP BY ALL ORDER BY ALL""",
    "tools": """
        SELECT CAST(started_at AT TIME ZONE 'UTC' AS DATE) AS day, tenant_id, tool,
            count(*) AS calls, count(*) FILTER (NOT ok) AS failures,
            count(*) FILTER (replayed) AS replays, quantile_cont(duration_ms, 0.95) AS p95_ms
        FROM silver_tool_calls GROUP BY ALL ORDER BY ALL""",
    "rules": """
        SELECT CAST(started_at AT TIME ZONE 'UTC' AS DATE) AS day, tenant_id, rule, outcome,
            count(*) AS lines
        FROM silver_decisions WHERE rule IS NOT NULL GROUP BY ALL ORDER BY ALL""",
}


class Warehouse:
    """One folder of Parquet. Opened for each piece of work, so nothing holds a lock on it."""

    name = "warehouse"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    # --- Connection --------------------------------------------------------------

    def _open(self) -> Any:
        try:
            import duckdb
        except ImportError:
            raise PermanentError("the warehouse needs duckdb: uv sync --group obs") from None
        # Nothing here reaches for the network, whatever a query mentions.
        settings = {
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "TimeZone": "UTC",
        }
        db = duckdb.connect(":memory:")
        for name, value in settings.items():
            db.execute(f"SET {name} = {value!r}")
        for table, columns in _BRONZE.items():
            files = self._files(table)
            db.execute(f"CREATE TABLE empty_{table} ({columns})")
            source = f"SELECT * FROM empty_{table}"
            if files:
                source = f"SELECT * FROM read_parquet({[str(f) for f in files]!r})"
            db.execute(f"CREATE VIEW {table} AS {source}")
        return db

    def _files(self, table: str) -> list[Path]:
        return sorted((self.root / "bronze" / table).glob("*.parquet"))

    def _write(self, db: Any, sql: str, path: Path, args: Sequence[Any] = ()) -> None:
        """Whole or not at all: a reader never sees half a file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        waiting = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        relation = db.execute(sql, args) if args else db.sql(sql)
        table = relation.to_arrow_table() if args else relation.arrow().read_all()
        db.register("waiting_rows", table)
        db.execute(f"COPY waiting_rows TO '{waiting}' (FORMAT parquet, COMPRESSION zstd)")
        db.unregister("waiting_rows")
        waiting.replace(path)

    # --- Bronze ------------------------------------------------------------------

    def ingest(self, spans: Iterable[Span]) -> int:
        """Add spans that are not here yet. Sending the same ones again changes nothing."""
        rows = [
            (
                s.tenant_id,
                s.run_id,
                s.span_id,
                s.parent_span_id,
                s.kind.value,
                s.name,
                s.started_at,
                s.duration_ms,
                s.status,
                canonical_dumps(s.attributes),
                s.trace_schema_version,
            )
            for s in spans
        ]
        return self._append("spans", rows, "tenant_id, run_id, span_id")

    def ingest_labels(self, labels: Iterable[Label]) -> int:
        rows = [
            (
                x.tenant_id,
                x.run_id,
                x.line_id,
                x.source.value,
                x.needs_human,
                x.correct,
                x.by,
                x.note,
                x.at,
            )
            for x in labels
        ]
        return self._append("labels", rows, "tenant_id, run_id, line_id, source, labelled_at")

    def _append(self, table: str, rows: list[tuple[Any, ...]], key: str) -> int:
        if not rows:
            return 0
        with self._open() as db:
            db.execute(f"CREATE TABLE arriving AS SELECT * FROM empty_{table}")
            marks = ", ".join("?" * len(rows[0]))
            db.executemany(f"INSERT INTO arriving VALUES ({marks})", rows)
            fresh = (
                f"SELECT DISTINCT ON ({key}) * FROM arriving"
                f" WHERE ({key}) NOT IN (SELECT ({key}) FROM {table}) ORDER BY {key}"
            )
            ((count,),) = db.execute(f"SELECT count(*) FROM ({fresh})").fetchall()
            if count:
                number = len(self._files(table)) + 1
                name = f"{number:06}-{uuid.uuid4().hex[:8]}.parquet"
                self._write(db, fresh, self.root / "bronze" / table / name)
        return int(count)

    def ingest_traces(self, traces: JsonlSink) -> int:
        """Every trace on disk. What is already here is skipped."""
        spans: list[Span] = []
        if traces.root.is_dir():
            for folder in sorted(p for p in traces.root.iterdir() if p.is_dir()):
                for run_id in traces.runs(folder.name):
                    spans += traces.read(folder.name, run_id)
        return self.ingest(spans)

    # --- Silver and gold ------------------------------------------------------------

    def rebuild(self) -> dict[str, int]:
        """Work silver and gold out again from bronze. Safe to run at any time."""
        counts: dict[str, int] = {}
        with self._open() as db:
            for layer, tables in (("silver", _SILVER), ("gold", _GOLD)):
                for table, sql in tables.items():
                    db.execute(f"CREATE TABLE {layer}_{table} AS {sql}")
                    path = self.root / layer / f"{table}.parquet"
                    self._write(db, f"SELECT * FROM {layer}_{table}", path)
                    ((rows,),) = db.execute(f"SELECT count(*) FROM {layer}_{table}").fetchall()
                    counts[f"{layer}.{table}"] = rows
        return counts

    def query(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Read silver and gold, as ``silver_runs``, ``gold_kpis`` and so on."""
        with self._open() as db:
            for layer, tables in (("silver", _SILVER), ("gold", _GOLD)):
                for table in tables:
                    path = self.root / layer / f"{table}.parquet"
                    if not path.exists():
                        raise PermanentError("the warehouse is empty: foreman warehouse rebuild")
                    db.execute(
                        f"CREATE VIEW {layer}_{table} AS SELECT * FROM read_parquet('{path}')"
                    )
            result = db.execute(sql, args)
            names = [column[0] for column in result.description]
            return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

    # --- Forgetting --------------------------------------------------------------------

    def _forget(self, keep: str, args: Sequence[Any]) -> int:
        """Rewrite the bronze files without some runs, then everything built from them."""
        gone = 0
        for table in _BRONZE:
            for path in self._files(table):
                with self._open() as db:
                    source = f"read_parquet('{path}')"
                    ((before,),) = db.execute(f"SELECT count(*) FROM {source}").fetchall()
                    ((after,),) = db.execute(
                        f"SELECT count(*) FROM {source} WHERE {keep}", args
                    ).fetchall()
                    if after == before:
                        continue
                    gone += before - after
                    if after:
                        self._write(db, f"SELECT * FROM {source} WHERE {keep}", path, args)
                    else:
                        path.unlink()
        if gone:
            self.rebuild()
        return gone

    def _runs_mentioning(self, tenant_id: str, entity_id: str) -> list[str]:
        with self._open() as db:
            rows = db.execute(
                "SELECT run_id, attributes FROM spans WHERE tenant_id = ?"
                " UNION ALL"
                " SELECT run_id, concat(note, ' ', labelled_by) FROM labels WHERE tenant_id = ?",
                (tenant_id, tenant_id),
            ).fetchall()
        return sorted({run_id for run_id, text in rows if mentions(text, entity_id)})

    async def erase_entity(self, tenant_id: str, entity_id: str) -> int:
        def work() -> int:
            runs = self._runs_mentioning(tenant_id, entity_id)
            if not runs:
                return 0
            return self._forget(
                "NOT (tenant_id = ? AND list_contains(?, run_id))", (tenant_id, runs)
            )

        return await asyncio.to_thread(work)

    async def mentions_entity(self, tenant_id: str, entity_id: str) -> bool:
        return bool(await asyncio.to_thread(self._runs_mentioning, tenant_id, entity_id))

    async def expire(self, tenant_id: str, before: datetime) -> int:
        def work() -> int:
            with self._open() as db:
                runs = [
                    r
                    for (r,) in db.execute(
                        "SELECT run_id FROM spans WHERE tenant_id = ? GROUP BY run_id"
                        " HAVING max(started_at) < ?",
                        (tenant_id, before),
                    ).fetchall()
                ]
            if not runs:
                return 0
            return self._forget(
                "NOT (tenant_id = ? AND list_contains(?, run_id))", (tenant_id, runs)
            )

        return await asyncio.to_thread(work)
