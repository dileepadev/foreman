"""Two- and three-way matching. Pure, total, and free of judgement.

Pure: the same inputs always give the same answer. Total: every input gives an
answer, so nothing here raises on valid domain objects.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from foreman.models.decisions import Variance
from foreman.models.procurement import (
    ConfirmedLine,
    GoodsReceipt,
    Invoice,
    OrderLine,
    PurchaseOrder,
)

__all__ = [
    "LinePair",
    "MatchStatus",
    "ThreeWayLine",
    "TwoWayMatch",
    "line_variance",
    "match_keys",
    "three_way_match",
    "two_way_match",
]


class LinePair(BaseModel):
    model_config = ConfigDict(frozen=True)

    ordered: OrderLine
    confirmed: ConfirmedLine


class TwoWayMatch(BaseModel):
    """Paired lines, and whatever was left over on each side."""

    model_config = ConfigDict(frozen=True)

    pairs: tuple[LinePair, ...]
    unconfirmed: tuple[OrderLine, ...]
    unordered: tuple[ConfirmedLine, ...]


def _norm(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def match_keys(
    left: Sequence[tuple[str, ...]], right: Sequence[tuple[str, ...]]
) -> list[tuple[int, int]]:
    """Pair items that share a key, strongest key first.

    Each item offers its keys in order of strength, with ``""`` for "none". A key
    only pairs items when it is unique on both sides: two lines for the same part
    cannot be told apart by part number, and guessing would confirm the wrong one.
    Swapping the arguments gives the same pairs, swapped.
    """
    pairs: list[tuple[int, int]] = []
    free_left, free_right = set(range(len(left))), set(range(len(right)))
    depth = min((len(keys) for keys in (*left, *right)), default=0)
    for rank in range(depth):
        by_left: dict[str, list[int]] = {}
        by_right: dict[str, list[int]] = {}
        for i in sorted(free_left):
            by_left.setdefault(left[i][rank], []).append(i)
        for j in sorted(free_right):
            by_right.setdefault(right[j][rank], []).append(j)
        for key, lefts in by_left.items():
            rights = by_right.get(key, [])
            if key and len(lefts) == 1 and len(rights) == 1:
                pairs.append((lefts[0], rights[0]))
                free_left.discard(lefts[0])
                free_right.discard(rights[0])
    return sorted(pairs)


def two_way_match(ordered: Sequence[OrderLine], confirmed: Sequence[ConfirmedLine]) -> TwoWayMatch:
    """Pair confirmation lines with order lines: by line ID, then part number, then text."""
    left = [(_norm(o.line_id), _norm(o.sku), _norm(o.description)) for o in ordered]
    right = [(_norm(c.line_ref), _norm(c.sku), _norm(c.description)) for c in confirmed]
    pairs = [
        (i, j)
        for i, j in match_keys(left, right)
        # A line ID that points at a different part is a contradiction, not a match.
        if not (right[j][1] and right[j][1] != left[i][1])
    ]
    used_left = {i for i, _ in pairs}
    used_right = {j for _, j in pairs}
    return TwoWayMatch(
        pairs=tuple(LinePair(ordered=ordered[i], confirmed=confirmed[j]) for i, j in pairs),
        unconfirmed=tuple(o for i, o in enumerate(ordered) if i not in used_left),
        unordered=tuple(c for j, c in enumerate(confirmed) if j not in used_right),
    )


def line_variance(
    ordered: OrderLine, confirmed: ConfirmedLine, *, promised: date | None = None
) -> Variance:
    """How far a confirmation is from its order. ``promised`` overrides the stated date."""
    effective = promised or confirmed.promised_date
    return Variance(
        line_id=ordered.line_id,
        price_variance=(confirmed.unit_price - ordered.unit_price) / ordered.unit_price,
        quantity_delta=confirmed.confirmed_quantity - ordered.quantity,
        slip_days=(effective - ordered.promised_date).days if effective else None,
    )


class MatchStatus(StrEnum):
    MATCHED = "MATCHED"
    NOT_RECEIVED = "NOT_RECEIVED"
    NOT_INVOICED = "NOT_INVOICED"
    NOT_ORDERED = "NOT_ORDERED"
    OVER_INVOICED = "OVER_INVOICED"
    OVER_RECEIVED = "OVER_RECEIVED"
    PRICE_MISMATCH = "PRICE_MISMATCH"


class ThreeWayLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    line_id: str
    status: MatchStatus
    ordered: int
    received: int
    invoiced: int
    price_variance: Decimal


def three_way_match(
    order: PurchaseOrder, receipt: GoodsReceipt, invoice: Invoice
) -> tuple[ThreeWayLine, ...]:
    """Order against receipt against invoice, one verdict per line.

    Every line that appears in any of the three documents gets a verdict. The
    checks run from most to least serious, so a line shows its worst problem.
    """
    received: dict[str, int] = {}
    for line in receipt.lines:
        received[line.line_id] = received.get(line.line_id, 0) + line.received_quantity
    invoiced: dict[str, int] = {}
    prices: dict[str, Decimal] = {}
    for item in invoice.lines:
        invoiced[item.line_id] = invoiced.get(item.line_id, 0) + item.quantity
        prices[item.line_id] = max(prices.get(item.line_id, Decimal(0)), item.unit_price)

    line_ids = [line.line_id for line in order.lines]
    line_ids += sorted((received.keys() | invoiced.keys()) - set(line_ids))
    results = []
    for line_id in line_ids:
        ordered = order.line(line_id)
        got, billed = received.get(line_id, 0), invoiced.get(line_id, 0)
        variance = Decimal(0)
        if ordered and line_id in prices:
            variance = (prices[line_id] - ordered.unit_price) / ordered.unit_price
        if ordered is None:
            status = MatchStatus.NOT_ORDERED
        elif billed > got:
            status = MatchStatus.OVER_INVOICED if got else MatchStatus.NOT_RECEIVED
        elif variance > 0:
            status = MatchStatus.PRICE_MISMATCH
        elif got > ordered.quantity:
            status = MatchStatus.OVER_RECEIVED
        elif got == 0:
            status = MatchStatus.NOT_RECEIVED
        elif billed == 0:
            status = MatchStatus.NOT_INVOICED
        else:
            status = MatchStatus.MATCHED
        results.append(
            ThreeWayLine(
                line_id=line_id,
                status=status,
                ordered=ordered.quantity if ordered else 0,
                received=got,
                invoiced=billed,
                price_variance=variance,
            )
        )
    return tuple(results)
