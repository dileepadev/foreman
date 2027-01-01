"""What the automation may do: run what it was written for, and publish nothing by itself."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def _notes_for() -> Callable[[str, str, str], str]:
    spec = importlib.util.spec_from_file_location(
        "release_notes", ROOT / "scripts" / "release_notes.py"
    )
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    found: Callable[[str, str, str], str] = module.notes_for
    return found


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_and_image_is_pinned_to_its_content(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    used = [u for u in re.findall(r"uses: (\S+)", text) if not u.startswith("./")]
    assert used
    assert [u for u in used if not re.search(r"@[0-9a-f]{40}$", u)] == []
    images = re.findall(r"(?:image: |^ +)((?:[\w.-]+/)+[\w.-]+:[\w.-]+\S*)$", text, re.MULTILINE)
    assert [i for i in images if "@sha256:" not in i] == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_a_workflow_may_only_read_unless_a_job_asks_for_more(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "\npermissions:\n  contents: read\n" in text
    assert "pull_request_target" not in text


def test_only_a_version_tag_can_publish() -> None:
    able = [p for p in WORKFLOWS if re.search(r"push: true|: write|release create", p.read_text())]
    assert [p.name for p in able] == ["release.yml"]
    trigger = able[0].read_text(encoding="utf-8").split("permissions:")[0]
    assert 'on:\n  push:\n    tags: ["v*"]\n' in trigger
    assert "branches" not in trigger


def test_a_rehearsal_of_the_release_may_only_read() -> None:
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    before, _, rest = text.partition("\n  rehearse:\n")
    rehearsal, _, publishing = rest.partition("\n  publish:\n")
    assert "if: github.event_name == 'workflow_dispatch'" in rehearsal
    assert publishing.startswith("    if: github.event_name == 'push'\n")
    for part in (before, rehearsal):
        assert not re.search(r"push: true|: write|release create|login-action", part)


FAKE_GH = """#!/bin/bash
echo "$*" >> calls
case "$1 $2" in
  "release view") [ -e exists ] ;;
  "release create") [ ! -e exists ] ;;
esac
"""


@pytest.mark.parametrize(
    ("tag", "exists", "expected"),
    [
        ("v1.2.0", False, "release create v1.2.0 --repo o/r --verify-tag --title v1.2.0 "
         "--notes-file notes.md --latest"),
        ("v1.2.0", True, "release edit v1.2.0 --repo o/r --verify-tag --draft=false --latest"),
        ("v1.2.0-rc.1", True, "release edit v1.2.0-rc.1 --repo o/r --verify-tag --draft=false "
         "--prerelease"),
    ],
)  # fmt: skip
def test_a_release_that_is_already_there_keeps_its_notes(
    tag: str, exists: bool, expected: str, tmp_path: Path
) -> None:
    """Runs the last step of the workflow as it is written, with a ``gh`` that only listens."""
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    script = textwrap.dedent(text.rpartition("        run: |\n")[2])
    (tmp_path / "gh").write_text(FAKE_GH, encoding="utf-8")
    (tmp_path / "gh").chmod(0o755)
    if exists:
        (tmp_path / "exists").touch()
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        check=True,
        timeout=30,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REF_NAME": tag,
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_RUN_ID": "1",
        },
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls[-1] == expected
    assert len([c for c in calls if c.startswith(("release create", "release edit"))]) == 1


def test_every_evaluation_can_read_documents_on_its_own_machine() -> None:
    """The router refuses to start otherwise, and the job would only show it when it runs."""
    text = (ROOT / ".github" / "workflows" / "eval.yml").read_text(encoding="utf-8")
    tiers = re.findall(r"FOREMAN_TIER_SMALL[:=] ?(.+?\])", text)
    assert len(tiers) == 2
    assert all("ollama" in tier for tier in tiers)
    assert text.count("compose up --detach --wait ollama") == 2


CHANGELOG = (
    "# Changelog\n\n## [v0.2.0] - {}\n\n### Added\n\n- Two.\n\n## [v0.1.0] - 2020-01-01\n\n- One.\n"
)


def test_the_notes_are_the_section_for_that_tag() -> None:
    text = CHANGELOG.format("2020-02-02")
    assert _notes_for()("v0.2.0", text, "0.2.0") == "### Added\n\n- Two."


@pytest.mark.parametrize(
    ("tag", "date", "version", "why"),
    [
        ("v0.2.0", "Unreleased", "0.2.0", "no release date"),
        ("v0.2.0", "2020-02-02", "0.1.0", "pyproject.toml says 0.1.0"),
        ("v0.3.0", "2020-02-02", "0.3.0", "no entry"),
    ],
)
def test_a_release_that_is_not_ready_is_refused(
    tag: str, date: str, version: str, why: str
) -> None:
    with pytest.raises(ValueError, match=why):
        _notes_for()(tag, CHANGELOG.format(date), version)
