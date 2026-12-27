"""Credentials do not reach a log, a trace or an error, however they got there."""

from __future__ import annotations

import json
from typing import Any

import pytest

from foreman.agent.tool_registry import ToolContext
from foreman.core.errors import PermanentError
from foreman.models.agent_state import ToolCall
from foreman.scenarios import SCENARIOS
from foreman.security.masking import contains_secret, mask_secrets, mask_value
from foreman.security.rbac import agent_principal
from tests.support import BUYER, app_for

BODY = "A1b2C3d4E5f6G7h8" * 3
#: Put together here, so that no scanner takes these for real ones.
SECRETS = {
    "openai": "sk-" + "proj-" + BODY,
    "anthropic": "sk-" + "ant-api03-" + BODY,
    "groq": "gsk" + "_" + BODY,
    "google": "AIza" + BODY[:35],
    "github": "ghp" + "_" + BODY[:36],
    "slack": "xoxb" + "-" + BODY[:24],
    "aws": "AKIA" + "ABCDEFGH12345678",
    "foreman": "fmn" + "_live_" + BODY,
    "jwt": "eyJ" + "hbGciOiJI." + "eyJzdWIiOiJ4." + "c2lnbmF0dXJl",
    "private key": "-----BEGIN " + "PRIVATE KEY-----\nMIIE\n-----END " + "PRIVATE KEY-----",
}


@pytest.mark.parametrize("name", SECRETS)
@pytest.mark.parametrize(
    "around",
    ["{}", "failed with {} at line 3", '{{"error": "bad key {}"}}', "https://x.test/?k={}"],
)
def test_a_key_is_masked_wherever_it_turns_up(name: str, around: str) -> None:
    text = around.format(SECRETS[name])
    assert contains_secret(text)
    assert SECRETS[name] not in mask_secrets(text)


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("sent Bearer abcdef123456789 twice", "Bearer"),
        ('{"client_secret": "hunter2hunter2"}', "client_secret"),
        ("password=correct-horse&user=x", "user=x"),
        ("postgresql://app:s3cretpass@db.test/x", "@db.test/x"),
    ],
)
def test_the_context_survives_and_the_value_does_not(text: str, kept: str) -> None:
    masked = mask_secrets(text)
    assert kept in masked
    for value in ("abcdef123456789", "hunter2hunter2", "correct-horse", "s3cretpass"):
        assert value not in masked


@pytest.mark.parametrize(
    "text", ["PO-1001", "SKU WDG-003-A at 12.50", "run_0f3a9c1e2b4d5f60", "the secret of good food"]
)
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert mask_secrets(text) == text


def test_masking_reaches_inside_a_structure() -> None:
    masked = mask_value({"a": [{"b": SECRETS["openai"]}], SECRETS["github"]: 1, "n": 3})
    assert not any(secret in json.dumps(masked) for secret in SECRETS.values())
    assert masked["n"] == 3


@pytest.mark.parametrize("error", [PermanentError, RuntimeError, ValueError])
async def test_a_key_in_an_error_reaches_neither_the_model_nor_the_trace(
    error: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    app = app_for(SCENARIOS["happy-path"])

    async def fail(*args: Any, **kwargs: Any) -> Any:
        raise error(f"401 for Authorization: Bearer {SECRETS['openai']}")

    monkeypatch.setattr(app.systems.erp, "order", fail)
    monkeypatch.setattr(app.systems.erp, "get", fail)
    context = ToolContext(agent_principal("demo"), BUYER, run_id="run_x")
    call = ToolCall(call_id="1", name="get_purchase_order", arguments={"po_number": "PO-1001"})
    with app.deps.tracer.run("run_x", "demo", "test", runtime="none"):
        result = await app.registry.dispatch(call, context)
    assert not result.ok
    written = result.model_dump_json() + "".join(
        s.model_dump_json() for s in app.spans("demo", "run_x")
    )
    assert SECRETS["openai"] not in written
    assert "[secret]" in written  # It was there to be masked, so the test means something.
