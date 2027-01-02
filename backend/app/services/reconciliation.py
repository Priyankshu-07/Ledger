from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ledger.balances import (
    EXCLUDED_DELIVERY_STATUSES,
    EXCLUDED_INVOICE_STATUSES,
    DeliveryEntry,
    InvoiceQuantityEntry,
    calculate_po_item_balance,
)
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
from app.ledger.state_machine import can_transition, transition_status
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


def _safe_transition(current: Any, target: Any) -> Any:
    if current == target:
        return current
    if can_transition(current, target):
        return transition_status(current, target)
    return current


async def _refresh_po_fulfilment_status(session: AsyncSession, po: PurchaseOrder) -> None:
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

    if can_transition(po.fulfilment_status, target_fulfil):
        po.fulfilment_status = transition_status(po.fulfilment_status, target_fulfil)
    po.status = _safe_transition(po.status, target_po_status)


async def _refresh_po_invoicing_status(session: AsyncSession, po: PurchaseOrder) -> None:
    inv_stmt = (
        select(Invoice)
        .where(Invoice.purchase_order_id == po.id)
        .options(selectinload(Invoice.items))
    )
    invoices = list((await session.execute(inv_stmt)).scalars().all())
    active_invoices = [i for i in invoices if i.status not in EXCLUDED_INVOICE_STATUSES]
    if not active_invoices:
        return

    invoices_by_po_item: dict[uuid.UUID, list[InvoiceQuantityEntry]] = defaultdict(list)
    for inv in active_invoices:
        for inv_item in inv.items:
            if inv_item.purchase_order_item_id is not None:
                invoices_by_po_item[inv_item.purchase_order_item_id].append(
                    InvoiceQuantityEntry(
                        document_id=f"{inv.id}:{inv_item.id}",
                        quantity=inv_item.invoiced_quantity,
                        status=inv.status,
                    )
                )

    all_invoiced = True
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
        return

    if can_transition(po.invoicing_status, target_inv):
        po.invoicing_status = transition_status(po.invoicing_status, target_inv)
    po.status = _safe_transition(po.status, target_po_status)


async def reconcile_delivery_against_po(
    session: AsyncSession,
    delivery: DeliveryReceipt,
) -> Match | None:
    """Deterministically link a delivery receipt to its PO and update PO fulfilment status."""
    po = await find_matching_purchase_order(
        session,
        vendor_id=delivery.vendor_id,
        po_number_ref=delivery.po_number_ref,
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

    if delivery.document_id is not None and po.document_id is not None:
        return await upsert_exact_document_match(
            session,
            source_document_id=delivery.document_id,
            candidate_document_id=po.document_id,
            match_details={
                "rule": "EXACT_VENDOR_AND_PO_NUMBER",
                "po_number": po.po_number,
                "delivery_number": delivery.delivery_number,
            },
        )
    return None


async def reconcile_invoice(
    session: AsyncSession,
    invoice: Invoice,
    *,
    is_final_invoice: bool = False,
    as_of_date: date | None = None,
) -> Reconciliation:
    """Run deterministic 2-way/3-way reconciliation for an invoice and persist results.

    Never auto-approves or auto-rejects an invoice; human approval belongs to M3.
    """
    po: PurchaseOrder | None = None
    if invoice.purchase_order_id is not None:
        po_stmt = (
            select(PurchaseOrder)
            .where(PurchaseOrder.id == invoice.purchase_order_id)
            .options(selectinload(PurchaseOrder.items))
        )
        po = (await session.execute(po_stmt)).scalar_one_or_none()
    elif invoice.po_number_ref:
        po = await find_matching_purchase_order(
            session,
            vendor_id=invoice.vendor_id,
            po_number_ref=invoice.po_number_ref,
        )

    if po is None:
        unmatched_disc = [
            {
                "code": "UNMATCHED_PO",
                "severity": DiscrepancySeverity.ERROR.value,
                "message": "No matching purchase order found for this vendor and PO reference",
                "explanation": (
                    f"Invoice {invoice.invoice_number} references PO {invoice.po_number_ref!r}, "
                    "but no matching purchase order exists for this vendor."
                ),
                "line_number": None,
                "sku": None,
                "expected": invoice.po_number_ref,
                "actual": None,
                "variance": None,
            }
        ]
        invoice.status = _safe_transition(invoice.status, InvoiceStatus.DISCREPANCY_DETECTED)
        reconciliation = Reconciliation(
            purchase_order_id=None,
            invoice_id=invoice.id,
            delivery_receipt_id=None,
            match_id=None,
            status=ReconciliationStatus.DISCREPANCY_FOUND,
            is_financially_valid=False,
            discrepancy_count=1,
            total_variance_amount=Decimal("0.0000"),
            discrepancy_summary=unmatched_disc,
            comparison_details={
                "outcome": "UNMATCHED",
                "po_number_ref": invoice.po_number_ref,
            },
        )
        session.add(reconciliation)
        await session.flush()
        return reconciliation

    invoice.purchase_order_id = po.id
    line_map = match_lines_to_po_items(invoice.items, po.items)
    for inv_item in invoice.items:
        matched_po_item = line_map.get(inv_item.id)
        if matched_po_item is not None:
            inv_item.purchase_order_item_id = matched_po_item.id

    match_record: Match | None = None
    if invoice.document_id is not None and po.document_id is not None:
        match_record = await upsert_exact_document_match(
            session,
            source_document_id=invoice.document_id,
            candidate_document_id=po.document_id,
            match_details={
                "rule": "EXACT_VENDOR_AND_PO_NUMBER",
                "po_number": po.po_number,
                "invoice_number": invoice.invoice_number,
            },
        )

    # Aggregate previously invoiced quantities from other active invoices on this PO.
    other_inv_stmt = (
        select(Invoice)
        .where(Invoice.purchase_order_id == po.id, Invoice.id != invoice.id)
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
    for inv_item in invoice.items:
        sku_label = inv_item.sku or f"LINE-{inv_item.line_number}"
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
            )
        )

    invoice_spec = InvoiceSpec(
        invoice_number=invoice.invoice_number,
        currency=invoice.currency,
        subtotal=invoice.subtotal,
        tax_amount=invoice.tax_amount,
        total_amount=invoice.total_amount,
        lines=inv_line_specs,
        is_final_invoice=is_final_invoice,
    )

    report = reconcile_invoice_against_po(
        invoice_spec,
        po_line_specs,
        po_currency=po.currency,
        deliveries=delivery_specs,
        previously_invoiced_by_line=previously_invoiced,
        as_of_date=as_of_date,
    )

    await session.flush()
    await _refresh_po_invoicing_status(session, po)

    error_codes = {
        d.code for d in report.discrepancies if d.severity == DiscrepancySeverity.ERROR
    }
    warning_codes = {
        d.code for d in report.discrepancies if d.severity == DiscrepancySeverity.WARNING
    }

    if not report.is_valid:
        if error_codes == {DiscrepancyCode.DELIVERY_PENDING}:
            outcome = "PENDING"
        else:
            outcome = "CONFIRMED_DISCREPANCY"
        rec_status = ReconciliationStatus.DISCREPANCY_FOUND
        invoice.status = _safe_transition(invoice.status, InvoiceStatus.DISCREPANCY_DETECTED)
    else:
        if (
            DiscrepancyCode.PARTIAL_DELIVERY in warning_codes
            or po.fulfilment_status == POFulfilmentStatus.PARTIALLY_DELIVERED
            or po.invoicing_status == POInvoicingStatus.PARTIALLY_INVOICED
        ):
            outcome = "PARTIALLY_MATCHED"
        else:
            outcome = "MATCHED"
        rec_status = ReconciliationStatus.MATCHED
        invoice.status = _safe_transition(invoice.status, InvoiceStatus.MATCHED)

    serialized_discrepancies = [
        _serialize_discrepancy(d, invoice.currency) for d in report.discrepancies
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
        invoice_id=invoice.id,
        delivery_receipt_id=active_deliveries[0].id if len(active_deliveries) == 1 else None,
        match_id=match_record.id if match_record is not None else None,
        status=rec_status,
        is_financially_valid=report.is_valid,
        discrepancy_count=len(serialized_discrepancies),
        total_variance_amount=report.total_variance,
        discrepancy_summary=serialized_discrepancies,
        comparison_details={
            "outcome": outcome,
            "currency": invoice.currency,
            "po_number": po.po_number,
            "invoice_number": invoice.invoice_number,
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
    session.add(reconciliation)
    await session.flush()

    for dr in active_deliveries:
        session.add(
            ReconciliationDelivery(
                reconciliation_id=reconciliation.id,
                delivery_receipt_id=dr.id,
            )
        )
    await session.flush()
    return reconciliation
