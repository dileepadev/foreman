"""The policies in force, and every policy that used to be.

Versions are never edited in place. Keeping the old ones is what lets a decision
made in March be explained with March's policy.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from foreman.rules.decision_tables import PolicyDocument, TableError, load_policy

__all__ = ["available_versions", "current_policy", "policy_version", "render_policy"]

_TABLES = Path(__file__).parent / "tables"


@lru_cache(maxsize=1)
def _all_policies() -> dict[int, PolicyDocument]:
    policies: dict[int, PolicyDocument] = {}
    for path in sorted(_TABLES.glob("policy_v*.toml")):
        document = load_policy(path)
        if path.stem != f"policy_v{document.version}":
            raise TableError(f"{path.name} declares version {document.version}")
        policies[document.version] = document
    return policies


def available_versions() -> tuple[int, ...]:
    return tuple(sorted(_all_policies()))


def policy_version(version: int) -> PolicyDocument:
    """A specific policy, current or historical."""
    try:
        return _all_policies()[version]
    except KeyError:
        raise KeyError(f"no policy version {version}; have {available_versions()}") from None


def current_policy() -> PolicyDocument:
    return policy_version(max(available_versions()))


def render_policy(policy: PolicyDocument) -> str:
    """The policy as Markdown tables, for a process owner to read."""
    out = [
        f"# Tolerance policy v{policy.version}",
        "",
        f"Effective from {policy.effective_from}. {policy.summary}",
    ]
    for table in sorted(policy.tables, key=lambda t: t.precedence):
        out += ["", f"## {table.name.capitalize()}: {table.question}", ""]
        out += [
            "| Rule | Condition | Outcome | Owner | Version |",
            "| --- | --- | --- | --- | --- |",
        ]
        out += [
            f"| `{r.rule_id}` | `{r.condition}` | `{r.outcome}` | {r.owner} | v{r.version} |"
            for r in table.rules
        ]
    return "\n".join(out) + "\n"
