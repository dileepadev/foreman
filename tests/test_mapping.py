"""Mapping proposes with evidence, and only a person can accept."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from foreman.bootstrap import build
from foreman.core.errors import PermanentError, PolicyViolation
from foreman.mapping.review import (
    FieldVerdict,
    IncompleteReview,
    MappingStore,
    accept,
    render_mapping,
)
from foreman.mapping.schema_mapper import FieldMapping, MappingProposal, propose
from foreman.models.procurement import OrderLine
from foreman.security.rbac import agent_principal
from foreman.utils.clock import FakeClock
from tests.support import MANAGER

FIELDS = ("line_id", "sku", "description", "quantity", "unit_price", "promised_date")


def erp_lines() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The mock ERP's own dialect beside the same lines as we know them."""
    app = build(clock=FakeClock())
    raw, known = [], []
    for order in app.mocks.world.orders.values():
        for line in order.lines:
            raw.append(app.mocks.erp._line(order, line))
            known.append(line.model_dump())
    return raw, known


def test_the_erps_dialect_is_recognised_from_its_values() -> None:
    raw, known = erp_lines()
    found = {m.target_field: m for m in propose("erp", raw, OrderLine, known=known).mappings}
    pairs = {f: (found[f].source_field, found[f].transform) for f in FIELDS}
    assert pairs == {
        "line_id": ("lineNo", None),
        "sku": ("materialNo", None),
        "description": ("shortText", None),
        "quantity": ("orderQty", None),
        # Pence, not pounds. Only the values can show that.
        "unit_price": ("unitPrice", "minor_units_to_decimal"),
        "promised_date": ("deliveryDate", "compact_to_date"),
    }


def test_a_price_goes_to_a_person_however_sure_the_mapper_is() -> None:
    raw, known = erp_lines()
    found = {m.target_field: m for m in propose("erp", raw, OrderLine, known=known).mappings}
    assert found["unit_price"].confidence >= 0.85
    assert found["unit_price"].requires_review
    assert not found["description"].requires_review


@given(st.floats(0, 1), st.floats(0, 1))
def test_review_follows_from_the_two_scores(confidence: float, weight: float) -> None:
    mapping = FieldMapping(source_field="a", target_field="b", confidence=confidence, weight=weight)
    assert mapping.requires_review == (confidence < 0.85 or weight >= 0.7)


def test_names_alone_are_never_enough() -> None:
    raw, _ = erp_lines()
    assert all(m.requires_review for m in propose("erp", raw, OrderLine).mappings)


def test_an_ambiguous_date_is_said_to_be_ambiguous() -> None:
    records = [{"DueDate": "03/04/2026"}, {"DueDate": "05/06/2026"}]
    (mapping,) = (
        m for m in propose("x", records, OrderLine).mappings if m.target_field == "promised_date"
    )
    assert mapping.transform == "day_first_to_date"
    assert mapping.confidence <= 0.6
    assert "other way round" in " ".join(mapping.evidence)


def test_known_records_must_line_up() -> None:
    with pytest.raises(ValueError, match="line up"):
        propose("x", [{"a": 1}], OrderLine, known=[{}, {}])


def accepted_all(proposal: MappingProposal) -> list[FieldVerdict]:
    return [FieldVerdict(target_field=m.target_field, verdict="accept") for m in proposal.mappings]


async def test_an_accepted_mapping_reads_the_records_it_was_made_from() -> None:
    raw, known = erp_lines()
    proposal = propose("erp", raw, OrderLine, known=known)
    store = MappingStore(clock=FakeClock())
    saved = await store.save(accept(proposal, accepted_all(proposal), reviewer=MANAGER))
    assert saved.version == 1
    lines = [OrderLine.model_validate(saved.apply(r)) for r in raw]
    assert lines == [OrderLine.model_validate(k) for k in known]

    second = await store.save(saved)
    assert second.version == 2
    assert (await store.get("erp", "OrderLine")) == second
    assert (await store.get("erp", "OrderLine", 1)) == saved
    assert await store.get("crm", "OrderLine") is None


def test_nothing_is_accepted_by_silence_or_by_an_agent() -> None:
    raw, known = erp_lines()
    proposal = propose("erp", raw, OrderLine, known=known)
    with pytest.raises(IncompleteReview, match="unit_price"):
        accept(proposal, [], reviewer=MANAGER)
    with pytest.raises(PolicyViolation):
        accept(proposal, accepted_all(proposal), reviewer=agent_principal("demo"))
    unknown = FieldVerdict(target_field="nonsense", verdict="accept")
    with pytest.raises(ValueError, match="no such field"):
        accept(proposal, [unknown], reviewer=MANAGER)


def test_a_reviewer_can_reject_a_field_or_choose_a_runner_up() -> None:
    first = FieldMapping(source_field="a", target_field="unit_price", confidence=0.9, weight=1)
    second = first.model_copy(update={"source_field": "b", "confidence": 0.5})
    proposal = MappingProposal(
        system="x", target="T", mappings=(first,), alternatives={"unit_price": (second,)}
    )
    choose = FieldVerdict(target_field="unit_price", verdict="accept", use_source="b")
    assert accept(proposal, [choose], reviewer=MANAGER).fields == (second,)
    reject = FieldVerdict(target_field="unit_price", verdict="reject")
    assert accept(proposal, [reject], reviewer=MANAGER).fields == ()
    invented = choose.model_copy(update={"use_source": "c"})
    with pytest.raises(ValueError, match="not suggested"):
        accept(proposal, [invented], reviewer=MANAGER)


def test_a_value_that_does_not_fit_is_refused_and_not_guessed() -> None:
    mapping = FieldMapping(
        source_field="d",
        target_field="promised_date",
        confidence=0.9,
        weight=0.8,
        transform="compact_to_date",
    )
    proposal = MappingProposal(system="x", target="T", mappings=(mapping,))
    ready = accept(
        proposal,
        [FieldVerdict(target_field="promised_date", verdict="accept")],
        reviewer=MANAGER,
    )
    assert ready.apply({"d": "20260612"}) == {"promised_date": date(2026, 6, 12)}
    with pytest.raises(PermanentError, match="does not fit"):
        ready.apply({"d": "12 June"})


def test_the_report_puts_the_costly_fields_first() -> None:
    raw, known = erp_lines()
    text = render_mapping(propose("erp", raw, OrderLine, known=known))
    assert text.index("unitPrice -> unit_price") < text.index("shortText -> description")
    assert "minor_units_to_decimal: 1250.0 becomes 12.5" in text
    assert "Not used:" in text


def test_money_is_exact_after_a_transform() -> None:
    from foreman.mapping.schema_mapper import TRANSFORMS

    assert TRANSFORMS["localised_to_decimal"]("1.234,56") == Decimal("1234.56")
    assert TRANSFORMS["minor_units_to_decimal"](1250.0) == Decimal("12.5")
