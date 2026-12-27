"""Promises about the code itself that the import contracts cannot express."""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SOURCE = ROOT / "src" / "foreman"

#: Everything that is not installed by a plain ``uv sync --no-dev``.
OPTIONAL = (
    "aiosqlite", "anthropic", "cryptography", "duckdb", "fastapi", "google", "jwt", "langfuse",
    "langgraph", "mcp", "neo4j", "numpy", "ollama", "openai", "opentelemetry", "pdfplumber",
    "pgvector", "psycopg", "pyarrow", "pypdf", "sse_starlette", "starlette", "uvicorn",
)  # fmt: skip


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def _within(package: str, names: set[str]) -> bool:
    return any(n == package or n.startswith(package + ".") for n in names)


def test_only_the_runtime_sees_both_the_rules_and_the_models() -> None:
    both = {
        str(path.relative_to(SOURCE))
        for path in SOURCE.rglob("*.py")
        if _within("foreman.rules", _imports(path)) and _within("foreman.providers", _imports(path))
    }
    assert {path.split("/")[0] for path in both} == {"runtime"}


def test_nothing_about_money_is_a_float() -> None:
    """A confidence may be one. A price, a value or a cost may not."""
    floats = set()
    for path in [*(SOURCE / "rules").rglob("*.py"), *(SOURCE / "models").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.AnnAssign | ast.arg) and node.annotation:
                named = {n.id for n in ast.walk(node.annotation) if isinstance(n, ast.Name)}
                if "float" in named:
                    floats.add(ast.unparse(node.target) if hasattr(node, "target") else node.arg)
    assert floats == {"confidence", "extraction_confidence"}


@pytest.mark.parametrize(
    "command",
    [
        ("run", "--scenario", "price-variance", "--trace"),
        ("eval", "--scenario", "happy-path"),
        ("models",),
        ("--help",),
    ],
    ids=lambda c: c[0].strip("-"),
)
def test_the_base_install_is_enough(command: tuple[str, ...], tmp_path: Path) -> None:
    """Four packages, no key and no network, which is what a clean clone has."""
    program = f"""
        import sys, socket

        class Missing:
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in {OPTIONAL!r}:
                    raise ModuleNotFoundError(f"No module named {{name!r}}", name=name)

        def refuse(*args, **kwargs):
            raise AssertionError("tried to use the network")

        sys.meta_path.insert(0, Missing())
        socket.socket.connect = refuse
        socket.getaddrinfo = refuse
        from foreman.cli import app
        app({list(command)!r})
    """
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(program)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
