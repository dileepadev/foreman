"""The documentation, held against the project: links, paths, commands and settings."""

from __future__ import annotations

import re
import subprocess
from functools import cache
from pathlib import Path

import pytest
from typer.main import get_command

from foreman.cli import app
from foreman.core.config import Settings

ROOT = Path(__file__).parents[1]
PAGES = sorted([*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")])

_FENCE = re.compile(r"^```.*?^```", re.M | re.S)
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_HEADING = re.compile(r"^#{1,6} (.+)$", re.M)
_PATH = re.compile(r"`((?:[\w.-]+/)+[\w.-]+\.(?:py|toml|sh|yml|json|jsonl|md))`")
_COMMAND = re.compile(r"(?:^|`|run |exec foreman )foreman ((?:[a-z][a-z-]*)(?: [a-z][a-z-]*)?)")
_SETTING = re.compile(r"FOREMAN_[A-Z][A-Z0-9_]*[A-Z0-9]")

#: Where a path in the text may start.
_BASES = (ROOT, ROOT / "src" / "foreman", ROOT / "src", ROOT / "docs", ROOT / "tests")
#: Names that a run makes. They are not in the repository.
_MADE = ("traces/", "warehouse/")
#: Read by the tests, or the name of a document.
_NOT_SETTINGS = {"FOREMAN_TEST_PGVECTOR_URL", "FOREMAN_TEST_NEO4J_URL", "FOREMAN_SPEC"}


def _name(page: Path) -> str:
    return str(page.relative_to(ROOT))


@cache
def _anchors(page: Path) -> set[str]:
    """The anchors GitHub makes of the headings."""
    seen: dict[str, int] = {}
    anchors = set()
    for heading in _HEADING.findall(_FENCE.sub("", page.read_text(encoding="utf-8"))):
        words = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "").strip().lower()
        slug = re.sub(r"[^\w\- ]", "", words).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(f"{slug}-{count}" if count else slug)
    return anchors


@pytest.mark.parametrize("page", PAGES, ids=_name)
def test_every_link_goes_somewhere(page: Path) -> None:
    broken = []
    for link in _LINK.findall(_FENCE.sub("", page.read_text(encoding="utf-8"))):
        if re.match(r"[a-z]+:", link):
            continue
        path, _, anchor = link.partition("#")
        target = (page.parent / path).resolve() if path else page
        if not target.exists() or (anchor and anchor not in _anchors(target)):
            broken.append(link)
    assert broken == []


@pytest.mark.parametrize("page", PAGES, ids=_name)
def test_every_path_exists(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    paths = set(_PATH.findall(text)) | {
        found.rstrip("./") for found in re.findall(r"\btests/[\w/.-]+", text)
    }
    missing = {
        p
        for p in paths
        if not p.startswith(_MADE) and not any((base / p).exists() for base in _BASES)
    }
    assert missing == set()


@pytest.mark.parametrize("page", PAGES, ids=_name)
def test_every_command_exists(page: Path) -> None:
    commands = getattr(get_command(app), "commands")  # noqa: B009
    unknown = set()
    for wanted in _COMMAND.findall(page.read_text(encoding="utf-8")):
        first, _, second = wanted.partition(" ")
        if first not in commands:
            unknown.add(first)
        elif second and (below := getattr(commands[first], "commands", None)) is not None:
            unknown |= {wanted} - {f"{first} {name}" for name in below}
    assert unknown == set()


@pytest.mark.parametrize("page", [*PAGES, ROOT / ".env.example"], ids=_name)
def test_every_setting_exists(page: Path) -> None:
    known = {f"FOREMAN_{name.upper()}" for name in Settings.model_fields} | _NOT_SETTINGS
    # Ports and passwords of the containers.
    known |= set(_SETTING.findall((ROOT / "docker-compose.yml").read_text(encoding="utf-8")))
    written = set(_SETTING.findall(page.read_text(encoding="utf-8")))
    assert written - known == set()


def test_every_decision_is_counted() -> None:
    """The number is written in words, in three places."""
    text = (ROOT / "docs" / "decisions.md").read_text(encoding="utf-8")
    assert len(re.findall(r"^## ADR-\d{3}", text, re.M)) == 29
    assert "Twenty-nine" in (ROOT / "docs" / "README.md").read_text(encoding="utf-8")


def test_nothing_private_is_checked_in() -> None:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )  # fmt: skip
    if listed.returncode:
        pytest.skip("not a git checkout")
    names = [Path(p).name for p in listed.stdout.splitlines()]
    assert not [n for n in names if n == ".env" or n.endswith((".db", ".pem", ".key"))]
