"""Print the changelog section for a tag, or say why it is not ready to be released.

    python scripts/release_notes.py v0.1.0

Needs nothing but Python, because the release job runs it before anything is installed.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]


def notes_for(tag: str, changelog: str, version: str) -> str:
    """The section's text without its heading. Raises ``ValueError`` when it is not ready."""
    if tag != f"v{version}":
        raise ValueError(f"the tag is {tag} and pyproject.toml says {version}")
    sections = re.split(r"^## (?=\[)", changelog, flags=re.MULTILINE)[1:]
    for section in sections:
        heading, _, body = section.partition("\n")
        if heading.startswith(f"[{tag}]"):
            if not re.search(r"\d{4}-\d{2}-\d{2}", heading):
                raise ValueError(f"the changelog entry for {tag} has no release date: {heading}")
            if not body.strip():
                raise ValueError(f"the changelog entry for {tag} is empty")
            return re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip()
    raise ValueError(f"the changelog has no entry for {tag}")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: release_notes.py TAG", file=sys.stderr)
        return 2
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    try:
        print(notes_for(sys.argv[1], changelog, project["version"]))
    except ValueError as exc:
        print(f"not ready: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
