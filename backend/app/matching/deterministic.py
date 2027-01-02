from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ledger.duplicates import normalize_doc_number
from app.models import Match, PurchaseOrder, PurchaseOrderItem
from app.models.enums import MatchMethod, MatchStatus


class _LineLike(Protocol):
    id: uuid.UUID
    line_number: int
    sku: str | None
    description: str


async def find_matching_purchase_order(
    session: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    po_number_ref: str | None,
) -> PurchaseOrder | None:
    """Exact vendor-scoped PO lookup using normalized document numbers."""
    if not po_number_ref or not po_number_ref.strip():
        return None

    normalized_ref = normalize_doc_number(po_number_ref)
    norm_col = func.upper(func.regexp_replace(func.btrim(PurchaseOrder.po_number), r"\s+", " ", "g"))

    stmt = (
        select(PurchaseOrder)
        .where(PurchaseOrder.vendor_id == vendor_id, norm_col == normalized_ref)
        .options(selectinload(PurchaseOrder.items))
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def match_lines_to_po_items(
    doc_lines: Sequence[_LineLike],
    po_items: Sequence[PurchaseOrderItem],
) -> dict[uuid.UUID, PurchaseOrderItem | None]:
    """Deterministically map invoice or delivery lines to PO items.

    Priority:
    1. Unique normalized SKU match.
    2. When duplicate SKUs exist on the PO, exact (line_number + normalized SKU).
    3. When SKU is absent, exact (line_number + normalized description).
    Ambiguous lines return None so reconciliation surfaces them explicitly.
    """
    po_by_sku: dict[str, list[PurchaseOrderItem]] = defaultdict(list)
    po_by_line_num: dict[int, PurchaseOrderItem] = {}

    for po_item in po_items:
        po_by_line_num[po_item.line_number] = po_item
        if po_item.sku and po_item.sku.strip():
            po_by_sku[po_item.sku.strip().upper()].append(po_item)

    result: dict[uuid.UUID, PurchaseOrderItem | None] = {}
    for line in doc_lines:
        sku_key = line.sku.strip().upper() if line.sku and line.sku.strip() else None
        if sku_key:
            candidates = po_by_sku.get(sku_key, [])
            if len(candidates) == 1:
                result[line.id] = candidates[0]
            elif len(candidates) > 1:
                by_num = po_by_line_num.get(line.line_number)
                if by_num is not None and by_num.sku and by_num.sku.strip().upper() == sku_key:
                    result[line.id] = by_num
                else:
                    result[line.id] = None
            else:
                result[line.id] = None
        else:
            by_num = po_by_line_num.get(line.line_number)
            if (
                by_num is not None
                and by_num.description.strip().lower() == line.description.strip().lower()
            ):
                result[line.id] = by_num
            else:
                result[line.id] = None

    return result


async def upsert_exact_document_match(
    session: AsyncSession,
    *,
    source_document_id: uuid.UUID,
    candidate_document_id: uuid.UUID,
    match_details: dict[str, Any],
) -> Match:
    """Create or return an exact document match respecting canonical pair uniqueness."""
    if source_document_id == candidate_document_id:
        raise ValueError("Cannot match a document to itself")

    low_id = min(source_document_id, candidate_document_id)
    high_id = max(source_document_id, candidate_document_id)

    existing_stmt = select(Match).where(
        func.least(Match.source_document_id, Match.candidate_document_id) == low_id,
        func.greatest(Match.source_document_id, Match.candidate_document_id) == high_id,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        return existing

    match = Match(
        source_document_id=source_document_id,
        candidate_document_id=candidate_document_id,
        match_method=MatchMethod.EXACT,
        confidence_score=Decimal("1.0000"),
        match_status=MatchStatus.CONFIRMED,
        match_details=match_details,
    )
    session.add(match)
    await session.flush()
    return match
