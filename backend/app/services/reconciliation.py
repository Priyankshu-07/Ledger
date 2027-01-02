from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ledger.balances import (
    EXCLUDED_DELIVERY_STATUSES,
    EXCLUDED_INVOICE_STATUSES,
    DeliveryEntry,
    InvoiceQuantityEntry,
    calculate_po_item_balance,
)
from app.ledger.duplicates import normalize_doc_number
from app.ledger.money import round_storage
from app.ledger.rules import (
    DeliveryStatusSpec,
    Discrepancy,
    DiscrepancyCode,
    DiscrepancySeverity,
    InvoiceLineSpec,
    InvoiceSpec,
    POLineSpec,
    reconcile_invoice_against_po,
)
from app.ledger.state_machine import transition_status
from app.matching.deterministic import (
    find_matching_purchase_order,
    match_lines_to_po_items,
    upsert_exact_document_match,
)
from app.models import (
    DeliveryReceipt,
    Invoice,
    Match,
    PurchaseOrder,
    Reconciliation,
    ReconciliationDelivery,
)
from app.models.enums import (
    InvoiceStatus,
    POFulfilmentStatus,
    POInvoicingStatus,
    PurchaseOrderStatus,
    ReconciliationStatus,
)

TERMINAL_INVOICE_STATUSES = frozenset({
    InvoiceStatus.APPROVED,
    InvoiceStatus.REJECTED,
    InvoiceStatus.CANCELLED,
})

# Only invoices that passed deterministic checks (or were approved) advance PO invoicing progress.
VALID_FOR_PO_INVOICING_STATUSES = frozenset({
    InvoiceStatus.MATCHED,
    InvoiceStatus.APPROVED,
})


class ReconciliationConflictError(ValueError):
    """Raised when reconciliation cannot run due to a finalized or conflicting entity state."""


def _format_discrepancy_explanation(discrepancy: Discrepancy, currency: str) -> str:
    code = discrepancy.code
    if code == DiscrepancyCode.PRICE_EXCEEDS_PO and discrepancy.expected is not None and discrepancy.actual is not None:
        exp = Decimal(str(discrepancy.expected))
        act = Decimal(str(discrepancy.actual))
        diff = act - exp
        return (
            f"Invoice unit price is {currency} {act}, whereas the purchase order unit price is "
            f"{currency} {exp}. Difference: {currency} {diff} per unit "
            f"({currency} {discrepancy.variance} total)."
        )
    if code == DiscrepancyCode.PRICE_BELOW_PO and discrepancy.expected is not None and discrepancy.actual is not None:
        exp = Decimal(str(discrepancy.expected))
        act = Decimal(str(discrepancy.actual))
        diff = exp - act
        return (
            f"Invoice unit price is {currency} {act}, which is {currency} {diff} per unit below "
            f"the purchase order unit price of {currency} {exp}."
        )
    if code == DiscrepancyCode.INVOICED_QTY_EXCEEDS_PO:
        return (
            f"Cumulative invoiced quantity ({discrepancy.actual}) for SKU {discrepancy.sku} "
            f"exceeds ordered PO quantity ({discrepancy.expected}) by {discrepancy.variance} units."
        )
    if code == DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED:
        return (
            f"Cumulative invoiced quantity ({discrepancy.actual}) for SKU {discrepancy.sku} "
            f"exceeds net undamaged delivered quantity ({discrepancy.expected}) by {discrepancy.variance} units."
        )
    if code == DiscrepancyCode.DELIVERY_PENDING:
        return (
            f"No delivery receipt has been recorded yet for SKU {discrepancy.sku} "
            f"({discrepancy.expected} ordered); delivery is pending and not a confirmed shortage."
        )
    if code == DiscrepancyCode.PARTIAL_DELIVERY:
        return (
            f"Partial delivery recorded for SKU {discrepancy.sku}: {discrepancy.actual} of "
            f"{discrepancy.expected} net units received; remaining shipment is still pending."
        )
    if code == DiscrepancyCode.CONFIRMED_DELIVERY_SHORTAGE:
        short_qty = abs(discrepancy.variance) if discrepancy.variance is not None else "unknown"
        return (
            f"Confirmed delivery shortage for SKU {discrepancy.sku}: {discrepancy.actual} of "
            f"{discrepancy.expected} net units received (short by {short_qty} units)."
        )
    if code == DiscrepancyCode.TAX_RATE_MISMATCH:
        return (
            f"Invoice tax rate ({discrepancy.actual}%) for SKU {discrepancy.sku} does not match "
            f"the purchase order tax rate ({discrepancy.expected}%)."
        )
    return discrepancy.message


def _serialize_discrepancy(discrepancy: Discrepancy, currency: str) -> dict[str, Any]:
    return {
        "code": discrepancy.code.value,
        "severity": discrepancy.severity.value,
        "message": discrepancy.message,
        "explanation": _format_discrepancy_explanation(discrepancy, currency),
        "line_number": discrepancy.line_number,
        "sku": discrepancy.sku,
        "expected": str(discrepancy.expected) if discrepancy.expected is not None else None,
        "actual": str(discrepancy.actual) if discrepancy.actual is not None else None,
        "variance": str(discrepancy.variance) if discrepancy.variance is not None else None,
    }


def _apply_transition(current: Any, target: Any) -> Any:
    """Explicitly allow legitimate no-ops while raising on illegal state transitions."""
    if current == target:
        return current
    return transition_status(current, target)


async def _refresh_po_fulfilment_status(session: AsyncSession, po: PurchaseOrder) -> None:
    if po.fulfilment_status in {POFulfilmentStatus.FULLY_DELIVERED, POFulfilmentStatus.SHORT_CLOSED}:
        return

    deliveries_stmt = (
        select(DeliveryReceipt)
        .where(DeliveryReceipt.purchase_order_id == po.id)
        .options(selectinload(DeliveryReceipt.items))
    )
    deliveries = list((await session.execute(deliveries_stmt)).scalars().all())
    active_deliveries = [d for d in deliveries if d.status not in EXCLUDED_DELIVERY_STATUSES]
    if not active_deliveries:
        return

    deliveries_by_po_item: dict[uuid.UUID, list[DeliveryEntry]] = defaultdict(list)
    for dr in active_deliveries:
        for d_item in dr.items:
            if d_item.purchase_order_item_id is not None:
                deliveries_by_po_item[d_item.purchase_order_item_id].append(
                    DeliveryEntry(
                        document_id=f"{dr.id}:{d_item.id}",
                        received_quantity=d_item.received_quantity,
                        damaged_quantity=d_item.damaged_quantity,
                        status=dr.status,
                    )
                )

    all_full = True
    any_delivered = False
    for po_item in po.items:
        bal = calculate_po_item_balance(
            sku=po_item.sku or f"LINE-{po_item.line_number}",
            ordered_quantity=po_item.ordered_quantity,
            deliveries=deliveries_by_po_item.get(po_item.id, ()),
        )
        if bal.net_delivered_quantity > 0:
            any_delivered = True
        if bal.remaining_to_deliver > 0:
            all_full = False

    if all_full and any_delivered:
        target_fulfil = POFulfilmentStatus.FULLY_DELIVERED
        target_po_status = PurchaseOrderStatus.DELIVERED
    elif any_delivered:
        target_fulfil = POFulfilmentStatus.PARTIALLY_DELIVERED
        target_po_status = PurchaseOrderStatus.PARTIALLY_DELIVERED
    else:
        return

    po.fulfilment_status = _apply_transition(po.fulfilment_status, target_fulfil)
    if po.status not in {PurchaseOrderStatus.CLOSED, PurchaseOrderStatus.CANCELLED}:
        po.status = _apply_transition(po.status, target_po_status)


async def refresh_po_invoicing_status(session: AsyncSession, po: PurchaseOrder) -> None:
    """Recompute PO invoicing status from all MATCHED and APPROVED invoices."""
    inv_stmt = (
        select(Invoice)
        .where(Invoice.purchase_order_id == po.id)
        .options(selectinload(Invoice.items))
    )
    invoices = list((await session.execute(inv_stmt)).scalars().all())
    # Discrepancy-flagged, rejected, or unverified invoices must not advance PO invoicing status.
    verified_invoices = [i for i in invoices if i.status in VALID_FOR_PO_INVOICING_STATUSES]

    invoices_by_po_item: dict[uuid.UUID, list[InvoiceQuantityEntry]] = defaultdict(list)
    for inv in verified_invoices:
        for inv_item in inv.items:
            if inv_item.purchase_order_item_id is not None:
                invoices_by_po_item[inv_item.purchase_order_item_id].append(
                    InvoiceQuantityEntry(
                        document_id=f"{inv.id}:{inv_item.id}",
                        quantity=inv_item.invoiced_quantity,
                        status=inv.status,
                    )
                )

    all_invoiced = bool(po.items)
    any_invoiced = False
    for po_item in po.items:
        bal = calculate_po_item_balance(
            sku=po_item.sku or f"LINE-{po_item.line_number}",
            ordered_quantity=po_item.ordered_quantity,
            invoices=invoices_by_po_item.get(po_item.id, ()),
        )
        if bal.net_invoiced_quantity > 0:
            any_invoiced = True
        if bal.remaining_to_invoice > 0:
            all_invoiced = False

    if all_invoiced and any_invoiced:
        target_inv = POInvoicingStatus.FULLY_INVOICED
        target_po_status = PurchaseOrderStatus.INVOICED
    elif any_invoiced:
        target_inv = POInvoicingStatus.PARTIALLY_INVOICED
        target_po_status = PurchaseOrderStatus.PARTIALLY_INVOICED
    else:
        target_inv = POInvoicingStatus.NOT_INVOICED
        if po.fulfilment_status == POFulfilmentStatus.FULLY_DELIVERED:
            target_po_status = PurchaseOrderStatus.DELIVERED
        elif po.fulfilment_status == POFulfilmentStatus.PARTIALLY_DELIVERED:
            target_po_status = PurchaseOrderStatus.PARTIALLY_DELIVERED
        else:
            target_po_status = PurchaseOrderStatus.ISSUED

    po.invoicing_status = _apply_transition(po.invoicing_status, target_inv)
    if po.status not in {PurchaseOrderStatus.CLOSED, PurchaseOrderStatus.CANCELLED}:
        po.status = _apply_transition(po.status, target_po_status)


_refresh_po_invoicing_status = refresh_po_invoicing_status


async def _supersede_and_insert_reconciliation(
    session: AsyncSession,
    *,
    invoice_id: uuid.UUID,
    new_rec: Reconciliation,
) -> Reconciliation:
    """Atomically supersede any active current reconciliation while preserving history."""
    prev_stmt = (
        select(Reconciliation)
        .where(Reconciliation.invoice_id == invoice_id, Reconciliation.is_current.is_(True))
        .with_for_update()
    )
    previous_rows = list((await session.execute(prev_stmt)).scalars().all())
    for prev in previous_rows:
        prev.is_current = False
    if previous_rows:
        await session.flush()

    new_rec.is_current = True
    session.add(new_rec)
    await session.flush()

    for prev in previous_rows:
        prev.superseded_by_id = new_rec.id
    if previous_rows:
        await session.flush()
    return new_rec


async def reconcile_delivery_against_po(
    session: AsyncSession,
    delivery: DeliveryReceipt,
    *,
    po: PurchaseOrder | None = None,
    reevaluate_pending: bool = True,
) -> Match | None:
    """Link a delivery receipt to its PO, refresh fulfilment, and re-evaluate PENDING invoices."""
    if po is None:
        po = await find_matching_purchase_order(
            session,
            vendor_id=delivery.vendor_id,
            po_number_ref=delivery.po_number_ref,
            for_update=True,
        )
    if po is None:
        return None

    delivery.purchase_order_id = po.id
    line_map = match_lines_to_po_items(delivery.items, po.items)
    for d_item in delivery.items:
        matched_po_item = line_map.get(d_item.id)
        if matched_po_item is not None:
            d_item.purchase_order_item_id = matched_po_item.id

    await session.flush()
    await _refresh_po_fulfilment_status(session, po)

    match_record: Match | None = None
    if delivery.document_id is not None and po.document_id is not None:
        match_record = await upsert_exact_document_match(
            session,
            source_document_id=delivery.document_id,
            candidate_document_id=po.document_id,
            match_details={
                "rule": "EXACT_VENDOR_AND_PO_NUMBER",
                "po_number": po.po_number,
                "delivery_number": delivery.delivery_number,
            },
        )

    if reevaluate_pending:
        pending_inv_stmt = (
            select(Invoice)
            .join(Reconciliation, Reconciliation.invoice_id == Invoice.id)
            .where(
                Invoice.purchase_order_id == po.id,
                Invoice.status.notin_(list(TERMINAL_INVOICE_STATUSES)),
                Reconciliation.is_current.is_(True),
            )
            .options(selectinload(Invoice.items))
        )
        candidate_invoices = list((await session.execute(pending_inv_stmt)).scalars().all())
        for inv in candidate_invoices:
            curr_rec = (
                await session.execute(
                    select(Reconciliation).where(
                        Reconciliation.invoice_id == inv.id,
                        Reconciliation.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if curr_rec is not None and (curr_rec.comparison_details or {}).get("outcome") == "PENDING":
                await reconcile_invoice(session, inv)

    return match_record


async def link_unlinked_documents_for_po(
    session: AsyncSession,
    po: PurchaseOrder,
) -> None:
    """Link previously uploaded deliveries and unmatched invoices when a PO arrives later."""
    normalized_po = normalize_doc_number(po.po_number)

    dr_norm = func.upper(
        func.regexp_replace(func.btrim(DeliveryReceipt.po_number_ref), r"\s+", " ", "g")
    )
    unlinked_dr_stmt = (
        select(DeliveryReceipt)
        .where(
            DeliveryReceipt.vendor_id == po.vendor_id,
            DeliveryReceipt.purchase_order_id.is_(None),
            DeliveryReceipt.po_number_ref.is_not(None),
            DeliveryReceipt.status.notin_(list(EXCLUDED_DELIVERY_STATUSES)),
            dr_norm == normalized_po,
        )
        .options(selectinload(DeliveryReceipt.items))
        .order_by(DeliveryReceipt.delivery_date, DeliveryReceipt.created_at, DeliveryReceipt.id)
    )
    unlinked_deliveries = list((await session.execute(unlinked_dr_stmt)).scalars().all())
    for dr in unlinked_deliveries:
        await reconcile_delivery_against_po(session, dr, po=po, reevaluate_pending=False)

    inv_norm = func.upper(
        func.regexp_replace(func.btrim(Invoice.po_number_ref), r"\s+", " ", "g")
    )
    unlinked_inv_stmt = (
        select(Invoice)
        .where(
            Invoice.vendor_id == po.vendor_id,
            Invoice.purchase_order_id.is_(None),
            Invoice.po_number_ref.is_not(None),
            Invoice.status.notin_(list(TERMINAL_INVOICE_STATUSES)),
            inv_norm == normalized_po,
        )
        .options(selectinload(Invoice.items))
        .order_by(Invoice.invoice_date, Invoice.created_at, Invoice.id)
    )
    unlinked_invoices = list((await session.execute(unlinked_inv_stmt)).scalars().all())
    for inv in unlinked_invoices:
        await reconcile_invoice(session, inv)


async def reconcile_invoice(
    session: AsyncSession,
    invoice: Invoice,
    *,
    is_final_invoice: bool | None = None,
    as_of_date: date | None = None,
    explicit_po_line_numbers: Mapping[uuid.UUID, int | None] | None = None,
) -> Reconciliation:
    """Run deterministic 2-way/3-way reconciliation for an invoice and persist results.

    Follows LOCK_ACQUISITION_ORDER (purchase_orders -> invoices -> reconciliations)
    and never auto-approves or auto-rejects an invoice.
    """
    # Step 1 & 2: Acquire locks strictly in LOCK_ACQUISITION_ORDER (purchase_orders -> invoices).
    # If po was initially None, lock the invoice inside a savepoint first; if a concurrent
    # PO upload linked purchase_order_id before we got the lock, roll back the savepoint
    # (releasing the invoice lock) and re-acquire PO -> Invoice in canonical order.
    po: PurchaseOrder | None = None
    target_po_id = invoice.purchase_order_id
    locked_inv: Invoice | None = None

    for _attempt in range(2):
        if target_po_id is not None:
            po_stmt = (
                select(PurchaseOrder)
                .where(PurchaseOrder.id == target_po_id)
                .options(selectinload(PurchaseOrder.items))
                .with_for_update()
            )
            po = (await session.execute(po_stmt)).scalar_one_or_none()
        elif invoice.po_number_ref:
            po = await find_matching_purchase_order(
                session,
                vendor_id=invoice.vendor_id,
                po_number_ref=invoice.po_number_ref,
                for_update=True,
            )

        if po is None:
            sp = await session.begin_nested()
            candidate_inv = (
                await session.execute(
                    select(Invoice)
                    .where(Invoice.id == invoice.id)
                    .options(selectinload(Invoice.items))
                    .with_for_update()
                )
            ).scalar_one()
            if candidate_inv.purchase_order_id is not None:
                # A concurrent transaction linked this invoice; release invoice lock and retry in PO -> Invoice order.
                target_po_id = candidate_inv.purchase_order_id
                await sp.rollback()
                continue
            await sp.commit()
            locked_inv = candidate_inv
            break

        locked_inv = (
            await session.execute(
                select(Invoice)
                .where(Invoice.id == invoice.id)
                .options(selectinload(Invoice.items))
                .with_for_update()
            )
        ).scalar_one()
        break

    assert locked_inv is not None

    if locked_inv.status in TERMINAL_INVOICE_STATUSES:
        raise ReconciliationConflictError(
            f"Cannot reconcile invoice in terminal status {locked_inv.status.value}"
        )

    effective_is_final = (
        is_final_invoice if is_final_invoice is not None else locked_inv.is_final_invoice
    )

    if po is None:
        unmatched_disc = [
            {
                "code": "UNMATCHED_PO",
                "severity": DiscrepancySeverity.ERROR.value,
                "message": "No matching purchase order found for this vendor and PO reference",
                "explanation": (
                    f"Invoice {locked_inv.invoice_number} references PO {locked_inv.po_number_ref!r}, "
                    "but no matching purchase order exists for this vendor."
                ),
                "line_number": None,
                "sku": None,
                "expected": locked_inv.po_number_ref,
                "actual": None,
                "variance": None,
            }
        ]
        locked_inv.status = _apply_transition(locked_inv.status, InvoiceStatus.DISCREPANCY_DETECTED)
        reconciliation = Reconciliation(
            purchase_order_id=None,
            invoice_id=locked_inv.id,
            delivery_receipt_id=None,
            match_id=None,
            status=ReconciliationStatus.DISCREPANCY_FOUND,
            is_financially_valid=False,
            discrepancy_count=1,
            total_variance_amount=Decimal("0.0000"),
            discrepancy_summary=unmatched_disc,
            comparison_details={
                "outcome": "UNMATCHED",
                "po_number_ref": locked_inv.po_number_ref,
            },
        )
        return await _supersede_and_insert_reconciliation(
            session, invoice_id=locked_inv.id, new_rec=reconciliation
        )

    locked_inv.purchase_order_id = po.id
    line_map = match_lines_to_po_items(
        locked_inv.items,
        po.items,
        explicit_po_line_numbers=explicit_po_line_numbers,
    )
    for inv_item in locked_inv.items:
        matched_po_item = line_map.get(inv_item.id)
        if matched_po_item is not None:
            inv_item.purchase_order_item_id = matched_po_item.id

    match_record: Match | None = None
    if locked_inv.document_id is not None and po.document_id is not None:
        match_record = await upsert_exact_document_match(
            session,
            source_document_id=locked_inv.document_id,
            candidate_document_id=po.document_id,
            match_details={
                "rule": "EXACT_VENDOR_AND_PO_NUMBER",
                "po_number": po.po_number,
                "invoice_number": locked_inv.invoice_number,
            },
        )

    # Aggregate previously invoiced quantities from other active invoices on this PO.
    other_inv_stmt = (
        select(Invoice)
        .where(Invoice.purchase_order_id == po.id, Invoice.id != locked_inv.id)
        .options(selectinload(Invoice.items))
    )
    other_invoices = [
        i
        for i in (await session.execute(other_inv_stmt)).scalars().all()
        if i.status not in EXCLUDED_INVOICE_STATUSES
    ]
    previously_invoiced: dict[str, Decimal] = defaultdict(lambda: Decimal("0.0000"))
    for other_inv in other_invoices:
        for other_item in other_inv.items:
            if other_item.purchase_order_item_id is not None:
                key = str(other_item.purchase_order_item_id)
                previously_invoiced[key] = round_storage(
                    previously_invoiced[key] + other_item.invoiced_quantity
                )

    # Aggregate all active delivery receipts for this PO (multiple partial deliveries supported).
    deliveries_stmt = (
        select(DeliveryReceipt)
        .where(DeliveryReceipt.purchase_order_id == po.id)
        .options(selectinload(DeliveryReceipt.items))
    )
    active_deliveries = [
        d
        for d in (await session.execute(deliveries_stmt)).scalars().all()
        if d.status not in EXCLUDED_DELIVERY_STATUSES
    ]

    deliv_entries_by_po_item: dict[uuid.UUID, list[DeliveryEntry]] = defaultdict(list)
    for dr in active_deliveries:
        for d_item in dr.items:
            if d_item.purchase_order_item_id is not None:
                deliv_entries_by_po_item[d_item.purchase_order_item_id].append(
                    DeliveryEntry(
                        document_id=f"{dr.id}:{d_item.id}",
                        received_quantity=d_item.received_quantity,
                        damaged_quantity=d_item.damaged_quantity,
                        status=dr.status,
                    )
                )

    po_line_specs: list[POLineSpec] = []
    delivery_specs: dict[str, DeliveryStatusSpec] = {}
    is_short_closed = po.fulfilment_status == POFulfilmentStatus.SHORT_CLOSED

    for po_item in po.items:
        sku_label = po_item.sku or f"LINE-{po_item.line_number}"
        po_line_id = str(po_item.id)
        po_line_specs.append(
            POLineSpec(
                sku=sku_label,
                unit_price=po_item.unit_price,
                ordered_quantity=po_item.ordered_quantity,
                tax_rate=po_item.tax_rate,
                line_number=po_item.line_number,
                po_line_id=po_line_id,
            )
        )
        entries = deliv_entries_by_po_item.get(po_item.id, [])
        if entries:
            bal = calculate_po_item_balance(
                sku=sku_label,
                ordered_quantity=po_item.ordered_quantity,
                deliveries=entries,
            )
            delivery_specs[po_line_id] = DeliveryStatusSpec(
                sku=sku_label,
                received_quantity=bal.delivered_quantity,
                damaged_quantity=bal.damaged_quantity,
                is_final_delivery=is_short_closed,
                expected_delivery_date=po.expected_delivery_date,
                has_delivery_receipt=True,
                po_line_id=po_line_id,
            )
        else:
            delivery_specs[po_line_id] = DeliveryStatusSpec(
                sku=sku_label,
                received_quantity=Decimal("0"),
                damaged_quantity=Decimal("0"),
                is_final_delivery=is_short_closed,
                expected_delivery_date=po.expected_delivery_date,
                has_delivery_receipt=False,
                po_line_id=po_line_id,
            )

    inv_line_specs: list[InvoiceLineSpec] = []
    for inv_item in locked_inv.items:
        sku_label = inv_item.sku or f"LINE-{inv_item.line_number}"
        explicit_po_num = (
            explicit_po_line_numbers.get(inv_item.id) if explicit_po_line_numbers else None
        )
        inv_line_specs.append(
            InvoiceLineSpec(
                line_number=inv_item.line_number,
                sku=sku_label,
                unit_price=inv_item.unit_price,
                quantity=inv_item.invoiced_quantity,
                tax_rate=inv_item.tax_rate,
                line_subtotal=inv_item.line_subtotal,
                tax_amount=inv_item.tax_amount,
                line_total=inv_item.line_total,
                po_line_id=str(inv_item.purchase_order_item_id)
                if inv_item.purchase_order_item_id is not None
                else None,
                po_line_number=explicit_po_num,
            )
        )

    invoice_spec = InvoiceSpec(
        invoice_number=locked_inv.invoice_number,
        currency=locked_inv.currency,
        subtotal=locked_inv.subtotal,
        tax_amount=locked_inv.tax_amount,
        total_amount=locked_inv.total_amount,
        lines=inv_line_specs,
        is_final_invoice=effective_is_final,
    )

    report = reconcile_invoice_against_po(
        invoice_spec,
        po_line_specs,
        po_currency=po.currency,
        deliveries=delivery_specs,
        previously_invoiced_by_line=previously_invoiced,
        as_of_date=as_of_date,
    )

    error_codes = {
        d.code for d in report.discrepancies if d.severity == DiscrepancySeverity.ERROR
    }
    warning_codes = {
        d.code for d in report.discrepancies if d.severity == DiscrepancySeverity.WARNING
    }

    if not report.is_valid:
        outcome = (
            "PENDING"
            if error_codes == {DiscrepancyCode.DELIVERY_PENDING}
            else "CONFIRMED_DISCREPANCY"
        )
        rec_status = ReconciliationStatus.DISCREPANCY_FOUND
        locked_inv.status = _apply_transition(locked_inv.status, InvoiceStatus.DISCREPANCY_DETECTED)
    else:
        locked_inv.status = _apply_transition(locked_inv.status, InvoiceStatus.MATCHED)
        rec_status = ReconciliationStatus.MATCHED

    await session.flush()
    await _refresh_po_invoicing_status(session, po)

    if report.is_valid:
        if (
            DiscrepancyCode.PARTIAL_DELIVERY in warning_codes
            or po.fulfilment_status == POFulfilmentStatus.PARTIALLY_DELIVERED
            or po.invoicing_status == POInvoicingStatus.PARTIALLY_INVOICED
        ):
            outcome = "PARTIALLY_MATCHED"
        else:
            outcome = "MATCHED"

    serialized_discrepancies = [
        _serialize_discrepancy(d, locked_inv.currency) for d in report.discrepancies
    ]
    serialized_deliveries = {
        key: {
            "sku": a.sku,
            "state": a.state.value,
            "ordered_quantity": str(a.ordered_quantity),
            "received_quantity": str(a.received_quantity),
            "damaged_quantity": str(a.damaged_quantity),
            "net_delivered_quantity": str(a.net_delivered_quantity),
            "pending_quantity": str(a.pending_quantity),
            "shortage_quantity": str(a.shortage_quantity),
            "is_overdue": a.is_overdue,
        }
        for key, a in report.delivery_assessments.items()
    }

    reconciliation = Reconciliation(
        purchase_order_id=po.id,
        invoice_id=locked_inv.id,
        delivery_receipt_id=active_deliveries[0].id if len(active_deliveries) == 1 else None,
        match_id=match_record.id if match_record is not None else None,
        status=rec_status,
        is_financially_valid=report.is_valid,
        discrepancy_count=len(serialized_discrepancies),
        total_variance_amount=report.total_variance,
        discrepancy_summary=serialized_discrepancies,
        comparison_details={
            "outcome": outcome,
            "currency": locked_inv.currency,
            "po_number": po.po_number,
            "invoice_number": locked_inv.invoice_number,
            "is_final_invoice": effective_is_final,
            "price_overbilling": str(report.price_overbilling),
            "quantity_overbilling": str(report.quantity_overbilling),
            "tax_overbilling": str(report.tax_overbilling),
            "total_overbilling": str(report.total_overbilling),
            "price_underbilling": str(report.price_underbilling),
            "quantity_underbilling": str(report.quantity_underbilling),
            "tax_underbilling": str(report.tax_underbilling),
            "total_underbilling": str(report.total_underbilling),
            "undelivered_billed_amount": str(report.undelivered_billed_amount),
            "total_variance": str(report.total_variance),
            "delivery_assessments": serialized_deliveries,
        },
    )
    reconciliation = await _supersede_and_insert_reconciliation(
        session, invoice_id=locked_inv.id, new_rec=reconciliation
    )

    for dr in active_deliveries:
        session.add(
            ReconciliationDelivery(
                reconciliation_id=reconciliation.id,
                delivery_receipt_id=dr.id,
            )
        )
    await session.flush()
    return reconciliation
