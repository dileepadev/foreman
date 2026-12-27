"""What is installed: that each package was chosen and written down, and under what licence."""

from __future__ import annotations

import re
import tomllib
from importlib.metadata import Distribution, distributions
from pathlib import Path

ROOT = Path(__file__).parents[1]

#: Words that mean copyleft, weak or strong, in a licence's name.
COPYLEFT = re.compile(r"GPL|MPL|Mozilla|EPL|Eclipse|CDDL|EUPL|Affero|Copyleft|SSPL|Commons", re.I)
#: The ones that are here all the same. ``docs/tech-stack.md`` section 11 says why.
ACCEPTED = {
    "certifi": "MPL",
    "hypothesis": "MPL",
    "meteorjson": "MPL",
    "pathspec": "MPL",
    "psycopg": "LGPL",
    "psycopg-binary": "LGPL",
}


def _licence(package: Distribution) -> str:
    about = package.metadata
    named = [c for c in about.get_all("Classifier") or [] if c.startswith("License ::")]
    # The old field sometimes holds the whole text. Its first line is the name.
    old = (about.get("License") or "").strip().split("\n")[0]
    return about.get("License-Expression") or "; ".join(named) or old


def test_no_licence_came_in_unnoticed() -> None:
    unknown, copyleft = [], {}
    for package in distributions():
        name, licence = package.metadata["Name"], _licence(package)
        if not licence:
            unknown.append(name)
        elif COPYLEFT.search(licence):
            copyleft[name] = licence
    assert unknown == []
    surprises = {n: x for n, x in copyleft.items() if ACCEPTED.get(n, "nothing") not in _short(x)}
    assert surprises == {}


def _short(licence: str) -> str:
    return licence.replace("Mozilla Public License", "MPL")


def test_every_dependency_is_written_down_with_its_group() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    text = (ROOT / "docs" / "tech-stack.md").read_text(encoding="utf-8")
    table = text.split("## 4. Dependency groups")[1].split("## 5.")[0]
    groups = {"*(base)*": project["project"]["dependencies"]}
    groups |= {f"`{name}`": listed for name, listed in project["dependency-groups"].items()}
    for group, listed in groups.items():
        row = next(line for line in table.splitlines() if line.startswith(f"| {group} |"))
        written = {name.strip() for name in row.split("|")[2].split(",")}
        assert written == {re.split(r"[><=~! ]", wanted)[0] for wanted in listed}, group


def test_the_base_install_stays_at_four_packages() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert len(project["project"]["dependencies"]) == 4
