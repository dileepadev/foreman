"""What every command needs: the system on this machine, and dates people can type."""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer

from foreman.bootstrap import Foreman, from_settings
from foreman.core.config import get_settings
from foreman.models.tenancy import Principal
from foreman.obs.tracing import JsonlSink
from foreman.obs.warehouse import Warehouse
from foreman.providers.mock import MockProvider
from foreman.scenarios import DOCUMENTS, SCENARIOS, Scenario

__all__ = [
    "TENANT",
    "documents_folder",
    "for_scenario",
    "keep",
    "local",
    "named",
    "one_of",
    "operator",
    "since",
    "stop",
    "warehouse",
]

TENANT = "local"
_AGO = re.compile(r"^(\d+)([mhdw])$")
_UNIT = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def operator(role: str = "buyer") -> Principal:
    """Whoever is at the terminal. The command line trusts its user, as a shell does."""
    return Principal(principal_id=f"cli:{role}", tenant_id=TENANT, role=role)


def stop(message: str) -> typer.Exit:
    """Say what is wrong and end with a failure: ``raise stop("...")``."""
    typer.echo(message, err=True)
    return typer.Exit(1)


def keep(path: Path, text: str) -> None:
    """Write a report, and the folder for it. The work behind it may have taken an hour."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")


def since(text: str | None) -> datetime | None:
    """``today``, ``90m``, ``24h``, ``7d``, or a date."""
    if text is None:
        return None
    now = datetime.now(UTC)
    if text == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if found := _AGO.match(text):
        return now - timedelta(**{_UNIT[found.group(2)]: int(found.group(1))})
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        raise typer.BadParameter(f"{text!r} is not a time. Try today, 24h, 7d or a date.") from None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def documents_folder() -> Path:
    """The folder named in the settings, or the demo's own contracts."""
    folder = get_settings().documents_dir
    return Path(folder) if folder else DOCUMENTS


def _built(**options: Any) -> Foreman:
    try:
        return from_settings(get_settings(), **options)
    except ValueError as exc:
        # Settings that do not go together. The message says which, and a stack trace does not.
        raise stop(f"The settings cannot be used: {exc}") from None


def local() -> Foreman:
    """The system on this machine, with every scenario's order in its ERP."""
    return _built()


def for_scenario(scenario: Scenario, **changes: Any) -> Foreman:
    """A scenario's own world and script, on this machine's files."""
    options = {"world": scenario.world(), "model": MockProvider(scenario.script())}
    app = _built(**(options | changes))
    if scenario.faults:
        scenario.faults(app.mocks)
    return app


def one_of(what: str, name: str, known: Collection[str]) -> str:
    if name not in known:
        raise typer.BadParameter(f"no {what} {name!r}. Try one of: {', '.join(known)}")
    return name


def named(name: str) -> Scenario:
    if name not in SCENARIOS:
        raise typer.BadParameter(f"no scenario {name!r}. Try one of: {', '.join(SCENARIOS)}")
    return SCENARIOS[name]


async def warehouse(app: Foreman) -> Warehouse:
    """The warehouse, brought up to date with the traces and labels on disk."""
    settings = get_settings()
    store = Warehouse(settings.warehouse_dir)
    store.ingest_traces(JsonlSink(settings.trace_dir))
    store.ingest_labels(await app.labels.all())
    store.rebuild()
    return store
