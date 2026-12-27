"""The commands, run as somebody would type them."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from foreman.cli import app
from foreman.commands.shared import since
from foreman.core.config import get_settings


@pytest.fixture(autouse=True)
def elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every command writes to the folder it is run in, so each test gets its own."""
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()


def foreman(*words: str, code: int = 0) -> Result:
    result = CliRunner().invoke(app, list(words))
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code == code, result.output
    return result


def run_id(result: Result) -> str:
    found = re.search(r"run_[0-9a-f]{16}", result.output)
    assert found
    return found.group()


def test_a_run_its_trace_and_the_list_of_runs() -> None:
    done = run_id(foreman("run", "--scenario", "happy-path"))
    assert "confirm_order_line" in foreman("trace", done).output
    assert done in foreman("runs").output
    assert done in foreman("runs", "list", "--status", "completed", "--since", "1h").output
    assert "No runs." in foreman("runs", "--status", "failed").output
    assert "CONFIRMED" in foreman("runs", "show", done).output
    foreman("runs", "show", "run_nope", code=1)
    foreman("trace", "run_nope", code=1)
    foreman("runs", "--status", "sleepy", code=2)
    foreman("run", "--scenario", "nope", code=2)


def test_a_review_is_decided_from_the_terminal() -> None:
    foreman("run", "--scenario", "price-variance")
    waiting = foreman("reviews").output
    review = re.search(r"rev_[0-9a-f]+", waiting)
    assert review
    assert "PRICE_TOL_003" in waiting
    assert "open     1" in foreman("reviews", "--stats").output
    decided = foreman("reviews", "approve", review.group(), "--needless", "--note", "agreed")
    assert "COMPLETED" in decided.output
    foreman("reviews", "approve", review.group(), code=1)
    foreman("reviews", "reject", "rev_nope", code=1)
    assert "Nothing is waiting." in foreman("reviews").output
    assert "0 items were late" in foreman("reviews", "age").output


def test_terms_of_the_reviewers_own() -> None:
    foreman("run", "--scenario", "price-variance")
    review = re.search(r"rev_[0-9a-f]+", foreman("reviews").output)
    assert review
    args = ("reviews", "modify", review.group(), "--quantity", "1000", "--price")
    foreman(*args, "cheap", code=2)
    assert "1000 @ 8.10" in foreman(*args, "8.10").output


def test_replaying_a_run_without_writing() -> None:
    done = run_id(foreman("run", "--scenario", "happy-path"))
    again = foreman("runs", "replay", done, "--dry-run").output
    assert "Nothing was written." in again
    # A dry run leaves no run behind either.
    assert foreman("runs").output.count("run_") == 1
    foreman("runs", "replay", done)
    assert foreman("runs").output.count("run_") == 2
    foreman("runs", "replay", "run_nope", code=1)


def test_nothing_to_resume() -> None:
    assert "Nothing was interrupted." in foreman("runs", "resume", "--all").output
    foreman("runs", "resume", code=2)
    foreman("runs", "resume", "run_nope", code=1)


def test_the_switches() -> None:
    assert "Everything is on." in foreman("switches").output
    foreman("writes", "disable")
    foreman("tools", "disable", "confirm_order_line")
    foreman("tools", "disable", "get_supplier", code=2)
    listed = foreman("switches").output
    assert "writes is off" in listed
    assert "tool:confirm_order_line" in listed
    # The work is captured for people, and nothing is written.
    assert "ESCALATED" in foreman("run", "--scenario", "happy-path").output
    foreman("writes", "enable")
    foreman("tools", "enable", "confirm_order_line")
    assert "status  COMPLETED" in foreman("run", "--scenario", "happy-path").output

    foreman("scenario", "pause", "happy-path")
    refused = foreman("run", "--scenario", "happy-path", code=1)
    assert "paused happy-path" in refused.output
    foreman("scenario", "resume", "happy-path")


def test_health_canary_shadow_and_eval() -> None:
    assert foreman("health").output.count("ok") == 4
    assert foreman("health", "--connector", "erp").output.count("ok") == 1
    foreman("health", "--connector", "fax", code=2)
    assert "FAIL" not in foreman("canary").output
    assert "Ready to act" in foreman("shadow").output
    report = Path("not/there/yet/report.md")
    foreman("eval", "--scenario", "happy-path", "--report", str(report))
    assert "1 of 1 scenarios" in report.read_text()


def test_the_judge_and_its_calibration() -> None:
    done = run_id(foreman("run", "--scenario", "price-variance"))
    assert "Advisory" in foreman("judge", "score", done).output
    assert "1 runs in" in foreman("judge", "sheet", "sheet.csv").output
    foreman("judge", "calibrate", "sheet.csv", code=1)
    sheet = Path("sheet.csv")
    sheet.write_text(sheet.read_text().replace(done + "," * 6, done + ",5,5,5,5,5,5"))
    calibrated = foreman("judge", "calibrate", "sheet.csv").output
    assert "advisory" in calibrated
    assert "may gate" not in calibrated


def test_an_audit_by_hand_shows_no_decision_and_finds_a_silent_error() -> None:
    done = run_id(foreman("run", "--scenario", "happy-path"))
    shown = foreman("audit", "next", "--rate", "1").output
    assert done in shown
    assert "PRICE_TOL" not in shown
    assert "CONFIRMED" not in shown
    foreman("audit", "answer", done, "L1", "--confirm", "--quantity", "100", "--price", "12.50")
    assert "Nothing left to check" in foreman("audit", "next", "--rate", "1").output
    assert "SILENT ERROR" in foreman("audit", "answer", done, "L2", "--person", code=2).output
    foreman("audit", "answer", done, "L99", "--person", code=1)
    assert "unbroken" in foreman("audit", "verify").output
    log = Path("audit.jsonl")
    log.write_text(log.read_text().replace("allowed", "denied", 1))
    foreman("audit", "verify", code=1)


def test_the_reports() -> None:
    pytest.importorskip("duckdb")
    foreman("run", "--scenario", "price-variance")
    foreman("metrics", "--compare", "baseline", code=1)
    assert "auto_resolution_rate" in foreman("metrics", "--save-baseline").output
    foreman("metrics", "--compare", "baseline")
    foreman("metrics", "--compare", "previous", code=2)
    foreman("metrics", "--compare", "previous", "--since", "1h")
    assert "price-variance" in foreman("cost", "--since", "today").output
    foreman("cost", "--group-by", "colour", code=2)
    listed = foreman("rules").output
    assert "PRICE_TOL_003" in listed
    assert "never" in listed
    assert "too little data" in foreman("drift").output
    assert "silver.runs" in foreman("warehouse", "rebuild").output


def test_documents_graph_and_forgetting() -> None:
    answer = foreman("ask", "What price increase is allowed for VLV-300-B?").output
    assert "5%" in answer
    assert "documents indexed" in foreman("index", "rebuild").output
    assert "edges" in foreman("graph", "rebuild").output
    foreman("run", "--scenario", "price-variance")
    foreman("erase", "SUP-1002", code=1)
    assert "Nothing mentions it now" in foreman("erase", "SUP-1002", "--yes").output
    assert "No runs." in foreman("runs").output


def test_old_work_goes_when_somebody_says_so() -> None:
    foreman("run", "--scenario", "happy-path")
    foreman("run", "--scenario", "price-variance")
    foreman("expire", "--older-than", "2000-01-01", "--yes")
    assert len(foreman("runs").output.splitlines()) == 2
    foreman("expire", "--older-than", "2100-01-01", code=1)
    assert "1  run_history" in foreman("expire", "--older-than", "2100-01-01", "--yes").output
    # The other one still waits for a person.
    assert len(foreman("runs").output.splitlines()) == 1
    foreman("audit", "verify")


def test_settings_that_do_not_go_together_are_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FOREMAN_ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("FOREMAN_TIER_SMALL", '["anthropic"]')
    assert "needs a local provider" in foreman("models", code=1).output


def test_configuration_shows_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FOREMAN_OPENAI_API_KEY", "not-a-real-key")
    shown = foreman("config").output
    assert "openai" in shown
    assert "not-a-real-key" not in shown
    assert "foreman" in foreman("version").output


@pytest.mark.parametrize("text", ["today", "90m", "24h", "7d", "2w", "2026-01-02"])
def test_times_people_type(text: str) -> None:
    found = since(text)
    assert found is not None
    assert found.tzinfo is not None


def test_a_time_nobody_can_read() -> None:
    foreman("runs", "--since", "yesterdayish", code=2)


@pytest.mark.parametrize("runtime", ["native", "langgraph"])
@pytest.mark.parametrize("pattern", ["react", "plan_execute"])
def test_a_run_can_choose_its_runtime_and_its_pattern(runtime: str, pattern: str) -> None:
    if runtime == "langgraph":
        pytest.importorskip("langgraph")
    told = ("run", "--scenario", "happy-path", "--runtime", runtime, "--pattern", pattern)
    assert "status  COMPLETED" in foreman(*told).output


def test_a_runtime_nobody_wrote() -> None:
    foreman("run", "--scenario", "happy-path", "--runtime", "steam", code=2)
    foreman("run", "--scenario", "happy-path", "--pattern", "guess", code=2)


def test_which_models_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "a script, free" in foreman("models").output
    monkeypatch.setenv("FOREMAN_TIER_LARGE", '["anthropic", "ollama"]')
    get_settings.cache_clear()
    pytest.importorskip("ollama")
    shown = foreman("models").output
    assert "claude-opus-5-6  skipped: it has no key" in shown
    assert "free, on this machine" in shown
    assert "0.00c of 100c" in shown


def test_hosted_models_can_be_switched_off() -> None:
    foreman("hosted", "disable")
    assert "hosted-models is off" in foreman("switches").output
    foreman("hosted", "enable")
    assert "Everything is on." in foreman("switches").output


def test_the_live_suite_uses_the_models_in_the_settings() -> None:
    # The settings name the script, so this is the same suite by the longer road.
    assert "1 of 1 scenarios" in foreman("eval", "--live", "--scenario", "happy-path").output
    foreman("eval", "--live", "--record", code=2)


def test_keys_are_shown_once_and_can_be_ended() -> None:
    pytest.importorskip("jwt")
    made = foreman("keys", "create", "nightly", "--role", "buyer", "--expires", "12h")
    key = made.stdout.strip().splitlines()[-1]
    listed = foreman("keys", "list").output
    assert "nightly" in listed
    assert key not in listed
    key_id = listed.split()[0]
    assert key not in foreman("keys", "rotate", key_id).stdout
    foreman("keys", "revoke", key_id)
    assert "revoked" in foreman("keys", "list").output
    foreman("keys", "revoke", "key_nope", code=1)
    foreman("keys", "create", "x", "--expires", "soon", code=2)


def test_a_service_account_needs_a_real_public_key(tmp_path: Path) -> None:
    pytest.importorskip("jwt")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    public = ec.generate_private_key(ec.SECP256R1()).public_key()
    pem = tmp_path / "public.pem"
    pem.write_bytes(
        public.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    told = ("accounts", "register", "nightly-job", "--public-key")
    assert "may now call as buyer" in foreman(*told, str(pem)).output
    assert "is disabled" in foreman("accounts", "disable", "nightly-job").output
    foreman(*told, "missing.pem", code=1)


def test_the_service_does_not_listen_to_everyone_without_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uvicorn = pytest.importorskip("uvicorn")
    started: list[tuple[str, int]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *_, host, port, **__: started.append((host, port)))
    assert "Authentication is off" in foreman("serve", "--host", "0.0.0.0", code=1).output
    foreman("serve", "--port", "8123")
    monkeypatch.setenv("FOREMAN_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    foreman("serve", "--host", "0.0.0.0")
    assert started == [("127.0.0.1", 8123), ("0.0.0.0", 8000)]
