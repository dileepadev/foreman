"""The rules decide money, so they are tested as properties and not only examples."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

import foreman.rules
from foreman.models.decisions import Outcome
from foreman.models.procurement import (
    ConfirmedLine,
    GoodsReceipt,
    Invoice,
    InvoiceLine,
    OrderLine,
    PurchaseOrder,
    ReceiptLine,
)
from foreman.rules.decision_tables import PolicyDocument, TableError, compile_condition, load_policy
from foreman.rules.engine import LineFacts, decide, evaluate_table
from foreman.rules.matching import (
    MatchStatus,
    line_variance,
    match_keys,
    three_way_match,
    two_way_match,
)
from foreman.rules.policies import available_versions, current_policy, policy_version, render_policy
from tests.support import DUE, confirmed_line, order_line

POLICIES = [policy_version(v) for v in available_versions()]
RATIO = st.decimals(min_value=-1, max_value=5, places=4, allow_nan=False)
AMOUNT = st.decimals(min_value=0, max_value=200_000, places=2, allow_nan=False)
UNIT = st.decimals(min_value=0, max_value=1, places=3, allow_nan=False)

FACTS = st.builds(
    LineFacts,
    price_variance=RATIO,
    line_value=AMOUNT,
    confirmed_quantity=st.integers(0, 1000),
    ordered_quantity=st.integers(1, 1000),
    is_short=st.booleans(),
    remainder_date_known=st.booleans(),
    remainder_slip_days=st.integers(-60, 60),
    date_known=st.booleans(),
    slip_days=st.integers(-60, 60),
    on_order=st.booleans(),
    on_confirmation=st.booleans(),
    price_sources_agree=st.booleans(),
    receipt_sources_agree=st.booleans(),
    confidence=UNIT,
    contract_known=st.booleans(),
    supplier_active=st.booleans(),
    currency_matches=st.booleans(),
    order_open=st.booleans(),
)


def _clean(**changes: Any) -> LineFacts:
    """A line with nothing wrong with it, except for ``changes``."""
    values: dict[str, Any] = {
        "line_value": Decimal(1000),
        "confirmed_quantity": 100,
        "ordered_quantity": 100,
        "date_known": True,
    }
    return LineFacts(**(values | changes))


# --- Properties of every table, at every version -------------------------------


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: f"v{p.version}")
@given(facts=FACTS)
def test_exactly_one_rule_speaks_in_every_table(policy: PolicyDocument, facts: LineFacts) -> None:
    """Exhaustive: no gap. Unambiguous: no overlap. Both, for any input at all."""
    values = dict(facts)
    for table in policy.tables:
        matched = [r.rule_id for r in table.rules if r.predicate(values)]
        assert len(matched) == 1, f"{table.name}: {matched} for {values}"


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: f"v{p.version}")
@given(facts=FACTS)
def test_a_decision_is_never_less_cautious_than_any_rule(
    policy: PolicyDocument, facts: LineFacts
) -> None:
    decision = decide(facts, policy)
    assert decision.outcome.severity == max(r.outcome.severity for r in decision.fired)
    assert decision.primary in decision.fired
    assert decision.primary.label in decision.explanation
    assert not decision.follow_ups or decision.outcome.permits_write


@given(facts=FACTS)
def test_the_same_facts_always_decide_the_same_way(facts: LineFacts) -> None:
    assert decide(facts, current_policy()) == decide(facts, current_policy())


@given(low=RATIO, high=RATIO, value=AMOUNT)
def test_a_higher_price_is_never_treated_more_kindly(
    low: Decimal, high: Decimal, value: Decimal
) -> None:
    low, high = max(Decimal(0), min(low, high)), max(Decimal(0), low, high)
    table = current_policy().table("price")
    first, _ = evaluate_table(table, {"price_variance": low, "line_value": value}, 2)
    second, _ = evaluate_table(table, {"price_variance": high, "line_value": value}, 2)
    assert second.outcome.severity >= first.outcome.severity


@given(facts=FACTS.filter(lambda f: not f.contract_known))
def test_without_a_contract_nothing_is_ever_written(facts: LineFacts) -> None:
    assert decide(facts, current_policy()).outcome is Outcome.BLOCK


# --- The boundaries people argue about -----------------------------------------


@pytest.mark.parametrize(
    ("change", "rule", "outcome"),
    [
        ({"price_variance": Decimal("0.03")}, "PRICE_TOL_001", Outcome.AUTO_CONFIRM),
        ({"price_variance": Decimal("0.0301")}, "PRICE_TOL_002", Outcome.AUTO_CONFIRM_FLAGGED),
        (
            {"price_variance": Decimal("0.042"), "line_value": Decimal(5000)},
            "PRICE_TOL_003",
            Outcome.ESCALATE_BUYER,
        ),
        ({"price_variance": Decimal("0.10")}, "PRICE_TOL_002", Outcome.AUTO_CONFIRM_FLAGGED),
        ({"price_variance": Decimal("0.1001")}, "PRICE_TOL_004", Outcome.ESCALATE_MANAGER),
        ({"confirmed_quantity": 80}, "QTY_002", Outcome.PARTIAL_CONFIRM),
        ({"confirmed_quantity": 101}, "QTY_003", Outcome.ESCALATE_BUYER),
        ({"confirmed_quantity": 0}, "QTY_004", Outcome.ESCALATE_BUYER),
        ({"slip_days": 7}, "DATE_002", Outcome.AUTO_CONFIRM_FLAGGED),
        ({"slip_days": 8}, "DATE_003", Outcome.ESCALATE_BUYER),
        ({"date_known": False}, "DATE_004", Outcome.ESCALATE_BUYER),
        ({"confidence": Decimal("0.9")}, "PRICE_TOL_001", Outcome.AUTO_CONFIRM),
        ({"confidence": Decimal("0.7")}, "CONF_002", Outcome.AUTO_CONFIRM_FLAGGED),
        ({"confidence": Decimal("0.699")}, "CONF_003", Outcome.ESCALATE_BUYER),
        ({"line_value": Decimal(5000)}, "PRICE_TOL_001", Outcome.AUTO_CONFIRM),
        ({"line_value": Decimal("5000.01")}, "SPEND_002", Outcome.ESCALATE_BUYER),
        ({"line_value": Decimal("25000.01")}, "SPEND_003", Outcome.ESCALATE_MANAGER),
        ({"on_confirmation": False}, "COV_002", Outcome.ESCALATE_BUYER),
        ({"on_order": False}, "COV_003", Outcome.ESCALATE_BUYER),
        ({"price_sources_agree": False}, "SRC_002", Outcome.ESCALATE_BUYER),
        ({"supplier_active": False}, "PRE_002", Outcome.BLOCK),
        ({"currency_matches": False}, "PRE_003", Outcome.BLOCK),
        ({"order_open": False}, "PRE_004", Outcome.BLOCK),
    ],
)
def test_boundaries(change: dict[str, Any], rule: str, outcome: Outcome) -> None:
    decision = decide(_clean(**change), current_policy())
    assert (decision.primary.rule_id, decision.outcome) == (rule, outcome)


def test_the_answer_shows_what_it_looked_at() -> None:
    decision = decide(
        _clean(price_variance=Decimal("0.042"), line_value=Decimal(8336)), current_policy()
    )
    assert decision.primary.label == "PRICE_TOL_003 v3"
    assert "price_variance=0.042, line_value=8336" in decision.explanation
    assert "SPEND_002 v1" in decision.explanation


def test_a_short_line_carries_its_follow_ups() -> None:
    decision = decide(_clean(confirmed_quantity=80, is_short=True), current_policy())
    assert {f.kind for f in decision.follow_ups} == {"chase_remainder", "request_remainder_date"}


def test_only_the_named_tables_are_asked() -> None:
    facts = _clean(date_known=False)
    assert decide(facts, current_policy(), only=("price", "spend")).outcome is Outcome.AUTO_CONFIRM


def test_an_old_decision_can_still_be_explained() -> None:
    """2.5% passed at version 2 of the policy and did not at version 1."""
    facts = _clean(price_variance=Decimal("0.025"), line_value=Decimal(6000))
    assert decide(facts, policy_version(1), only=("price",)).outcome is Outcome.ESCALATE_BUYER
    assert decide(facts, policy_version(2), only=("price",)).outcome is Outcome.AUTO_CONFIRM
    with pytest.raises(KeyError):
        policy_version(99)


def test_the_policy_reads_as_text_and_names_every_rule_owner() -> None:
    text = render_policy(current_policy())
    for table in current_policy().tables:
        for rule in table.rules:
            assert rule.rule_id in text
            assert rule.owner
            assert rule.description


# --- Loading tables ------------------------------------------------------------

TABLE = """
policy_version = 1
effective_from = "2026-01-01"
summary = "test"
[tables.t]
question = "?"
precedence = 1
inputs = ["x"]
[[tables.t.rules]]
id = "T_001"
version = 1
owner = "o"
when = "{when}"
outcome = "AUTO_CONFIRM"
description = "d"
"""


@pytest.mark.parametrize(
    "condition",
    [
        "__import__('os').system('true')",
        "x.real > 0",
        "[x for x in (1,)]",
        "x + 1 > 2",
        "x is None",
        "x in (1, 2)",
        "lambda: x",
        "abs(x, 1)",
        "max(x, 1)",
        "y > 1",
        "'text' == x",
        "x >",
    ],
)
def test_a_condition_can_compare_and_do_nothing_else(condition: str) -> None:
    with pytest.raises(TableError):
        compile_condition(condition, frozenset({"x"}))


def test_conditions_compare_exactly() -> None:
    allowed = frozenset({"x"})
    assert compile_condition("x == 0.1", allowed)({"x": Decimal("0.1")})
    assert compile_condition("abs(x) <= 2 and not x > 0", allowed)({"x": -2})
    assert compile_condition("x < -1 or x == True", allowed)({"x": True})


def test_a_gap_in_a_table_goes_to_a_person() -> None:
    table = load_policy(TABLE.format(when="x > 10")).table("t")
    reference, follow_up = evaluate_table(table, {"x": 1}, 1)
    assert reference.rule_id == "T_UNMATCHED"
    assert reference.outcome is Outcome.ESCALATE_MANAGER
    assert follow_up is None


def test_bad_policy_documents_do_not_load(tmp_path: Path) -> None:
    good = TABLE.format(when="x > 1")
    second = good[good.index("[[tables") :]
    path = tmp_path / "policy.toml"
    path.write_text(good, encoding="utf-8")
    assert load_policy(path).version == 1
    for broken in (
        "not toml",
        good.replace("policy_version = 1", ""),
        good.replace("AUTO_CONFIRM", "MAYBE"),
        good + second,  # the same rule ID twice
        good[: good.index("[[tables")] + "rules = []\n",
        good + good[good.index("[tables.t]") :].replace("tables.t", "tables.u").replace("T_", "U_"),
    ):
        with pytest.raises(TableError):
            load_policy(broken)
    with pytest.raises(KeyError):
        load_policy(good).table("nope")


# --- Matching ------------------------------------------------------------------

KEY = st.sampled_from(["", "a", "b", "c"])
ROWS = st.lists(st.tuples(KEY, KEY), max_size=6)


@given(left=ROWS, right=ROWS)
def test_matching_is_symmetric_and_one_to_one(
    left: list[tuple[str, ...]], right: list[tuple[str, ...]]
) -> None:
    pairs = match_keys(left, right)
    assert sorted((j, i) for i, j in pairs) == match_keys(right, left)
    assert len({i for i, _ in pairs}) == len({j for _, j in pairs}) == len(pairs)


LINES = st.lists(st.sampled_from(["L1", "L2", "L3", "L4", "L5"]), unique=True, max_size=5)


@given(ordered=LINES, confirmed=LINES)
def test_no_line_is_ever_lost(ordered: list[str], confirmed: list[str]) -> None:
    result = two_way_match([order_line(i) for i in ordered], [confirmed_line(i) for i in confirmed])
    assert {p.ordered.line_id for p in result.pairs} == set(ordered) & set(confirmed)
    assert {o.line_id for o in result.unconfirmed} == set(ordered) - set(confirmed)
    assert {c.line_ref for c in result.unordered} == set(confirmed) - set(ordered)


def test_lines_pair_by_part_number_and_then_by_text() -> None:
    ordered = [order_line("L1", sku="A-1"), order_line("L2", sku="B-2", description="Blue  Cap")]
    confirmed = [
        confirmed_line(None, sku="a-1"),
        confirmed_line(None, sku=None, description="blue cap"),
    ]
    pairs = two_way_match(ordered, confirmed).pairs
    assert [(p.ordered.line_id, p.confirmed.description) for p in pairs] == [
        ("L1", "Item None"),
        ("L2", "blue cap"),
    ]


def test_two_lines_for_one_part_are_not_guessed_between() -> None:
    ordered = [order_line("L1", sku="A"), order_line("L2", sku="A")]
    result = two_way_match(ordered, [confirmed_line(None, sku="A", description="")])
    assert not result.pairs
    assert len(result.unconfirmed) == 2
    assert len(result.unordered) == 1


def test_a_line_number_with_the_wrong_part_is_a_contradiction() -> None:
    result = two_way_match([order_line("L1", sku="A")], [confirmed_line("L1", sku="B")])
    assert not result.pairs


def _variance(ordered: OrderLine, confirmed: ConfirmedLine, promised: date | None = None) -> Any:
    return line_variance(ordered, confirmed, promised=promised)


def test_variance_is_measured_against_the_order() -> None:
    found = _variance(
        order_line(unit_price=Decimal("8.00")),
        confirmed_line(unit_price=Decimal("8.336"), confirmed_quantity=80),
    )
    assert (found.price_variance, found.quantity_delta, found.slip_days) == (
        Decimal("0.042"),
        -20,
        0,
    )
    assert _variance(order_line(), confirmed_line(promised_date=None)).slip_days is None
    moved = _variance(order_line(), confirmed_line(), DUE + timedelta(days=3))
    assert moved.slip_days == 3


def _three_way(received: int | None, invoiced: int | None, price: str = "10.00") -> MatchStatus:
    order = PurchaseOrder(
        po_number="PO-1", supplier_id="S", currency="GBP", lines=(order_line("L1"),)
    )
    other_receipt = ReceiptLine(line_id="X", received_quantity=1)
    other_invoice = InvoiceLine(line_id="X", quantity=1, unit_price=Decimal(1))
    receipt = GoodsReceipt(
        receipt_id="G",
        po_number="PO-1",
        received_at=datetime(2026, 6, 12, tzinfo=UTC),
        lines=(other_receipt,)
        if received is None
        else (ReceiptLine(line_id="L1", received_quantity=received), other_receipt),
    )
    invoice = Invoice(
        invoice_id="I",
        po_number="PO-1",
        currency="GBP",
        lines=(other_invoice,)
        if invoiced is None
        else (
            InvoiceLine(line_id="L1", quantity=invoiced, unit_price=Decimal(price)),
            other_invoice,
        ),
    )
    lines = {line.line_id: line for line in three_way_match(order, receipt, invoice)}
    assert lines["X"].status is MatchStatus.NOT_ORDERED
    return lines["L1"].status


@pytest.mark.parametrize(
    ("received", "invoiced", "price", "expected"),
    [
        (100, 100, "10.00", MatchStatus.MATCHED),
        (100, 100, "9.50", MatchStatus.MATCHED),
        (100, 100, "10.01", MatchStatus.PRICE_MISMATCH),
        (90, 100, "10.00", MatchStatus.OVER_INVOICED),
        (None, 100, "10.00", MatchStatus.NOT_RECEIVED),
        (None, None, "10.00", MatchStatus.NOT_RECEIVED),
        (100, None, "10.00", MatchStatus.NOT_INVOICED),
        (120, 100, "10.00", MatchStatus.OVER_RECEIVED),
    ],
)
def test_three_way_match(
    received: int | None, invoiced: int | None, price: str, expected: MatchStatus
) -> None:
    assert _three_way(received, invoiced, price) is expected


# --- What the package may not do -----------------------------------------------


def test_no_rule_can_reach_a_model_or_the_network() -> None:
    allowed = ("foreman.models", "foreman.rules", "foreman.core", "pydantic", "__future__")
    standard = {"ast", "operator", "tomllib", "collections", "decimal", "pathlib", "typing",
                "datetime", "enum", "functools", "importlib", "re"}  # fmt: skip
    for path in Path(foreman.rules.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.startswith(allowed) or name.split(".")[0] in standard, (path, name)
