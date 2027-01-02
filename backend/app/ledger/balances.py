from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.ledger.money import NumericInput, round_currency, round_storage, to_decimal
from app.models.enums import CreditNoteStatus, DeliveryStatus, InvoiceStatus

EXCLUDED_DELIVERY_STATUSES = frozenset({DeliveryStatus.CANCELLED})
EXCLUDED_INVOICE_STATUSES = frozenset({InvoiceStatus.CANCELLED, InvoiceStatus.REJECTED})
EXCLUDED_CREDIT_STATUSES = frozenset({CreditNoteStatus.CANCELLED})


class DuplicateBalanceEntryError(ValueError):
    """Raised when the same document ID appears more than once in a balance calculation."""


class OverCreditError(ValueError):
    """Raised when credited quantity or amount exceeds the corresponding invoiced total."""


@dataclass(frozen=True, slots=True)
class DeliveryEntry:
    """Gross received quantity and damaged subset for a single delivery receipt line."""

    document_id: str
    received_quantity: NumericInput
    damaged_quantity: NumericInput = Decimal("0")
    status: DeliveryStatus = DeliveryStatus.VERIFIED


@dataclass(frozen=True, slots=True)
class InvoiceQuantityEntry:
    document_id: str
    quantity: NumericInput
    status: InvoiceStatus = InvoiceStatus.APPROVED


@dataclass(frozen=True, slots=True)
class CreditQuantityEntry:
    document_id: str
    quantity: NumericInput
    status: CreditNoteStatus = CreditNoteStatus.APPLIED


@dataclass(frozen=True, slots=True)
class InvoiceAmountEntry:
    document_id: str
    amount: NumericInput
    status: InvoiceStatus = InvoiceStatus.APPROVED


@dataclass(frozen=True, slots=True)
class CreditAmountEntry:
    document_id: str
    amount: NumericInput
    status: CreditNoteStatus = CreditNoteStatus.APPLIED


@dataclass(frozen=True, slots=True)
class POItemBalance:
    sku: str
    ordered_quantity: Decimal
    delivered_quantity: Decimal
    damaged_quantity: Decimal
    net_delivered_quantity: Decimal
    invoiced_quantity: Decimal
    credited_quantity: Decimal
    net_invoiced_quantity: Decimal
    remaining_to_deliver: Decimal
    remaining_to_invoice: Decimal
    unbilled_delivered_quantity: Decimal
    over_delivered_quantity: Decimal
    over_invoiced_quantity: Decimal
    over_billed_against_delivery_quantity: Decimal


@dataclass(frozen=True, slots=True)
class POFinancialBalance:
    ordered_amount: Decimal
    invoiced_amount: Decimal
    credited_amount: Decimal
    net_invoiced_amount: Decimal
    remaining_amount: Decimal
    overbilled_amount: Decimal


def _normalize_doc_id(doc_id: str, *, label: str) -> str:
    if not isinstance(doc_id, str) or not doc_id.strip():
        raise ValueError(f"{label} document_id must be a non-blank string")
    return doc_id.strip()


def calculate_po_item_balance(
    sku: str,
    ordered_quantity: NumericInput,
    deliveries: Sequence[DeliveryEntry] = (),
    invoices: Sequence[InvoiceQuantityEntry] = (),
    *,
    credits: Sequence[CreditQuantityEntry] = (),
) -> POItemBalance:
    """Compute item-level delivery and billing balances using ID-deduplicated entries.

    Conventions:
    - received_quantity is gross received (good + damaged).
    - damaged_quantity cannot exceed received_quantity on a delivery entry.
    - net_delivered_quantity = received_quantity - damaged_quantity.
    - Cancelled deliveries/credits and cancelled/rejected invoices are excluded.
    """
    ordered = round_storage(to_decimal(ordered_quantity, field_name="ordered_quantity"))
    if ordered <= 0:
        raise ValueError("ordered_quantity must be positive")

    seen_delivery_ids: set[str] = set()
    delivered = Decimal("0")
    damaged = Decimal("0")
    for entry in deliveries:
        doc_id = _normalize_doc_id(entry.document_id, label="delivery")
        if doc_id in seen_delivery_ids:
            raise DuplicateBalanceEntryError(f"Duplicate delivery document_id: {doc_id!r}")
        seen_delivery_ids.add(doc_id)

        rec = to_decimal(entry.received_quantity, field_name="received_quantity")
        dmg = to_decimal(entry.damaged_quantity, field_name="damaged_quantity")
        if rec < 0 or dmg < 0:
            raise ValueError("received_quantity and damaged_quantity cannot be negative")
        if dmg > rec:
            raise ValueError(
                f"damaged_quantity ({dmg}) cannot exceed received_quantity ({rec}) on delivery {doc_id!r}"
            )
        if entry.status in EXCLUDED_DELIVERY_STATUSES:
            continue
        delivered += rec
        damaged += dmg

    seen_invoice_ids: set[str] = set()
    invoiced = Decimal("0")
    for entry in invoices:
        doc_id = _normalize_doc_id(entry.document_id, label="invoice")
        if doc_id in seen_invoice_ids:
            raise DuplicateBalanceEntryError(f"Duplicate invoice document_id: {doc_id!r}")
        seen_invoice_ids.add(doc_id)

        qty = to_decimal(entry.quantity, field_name="invoiced_quantity")
        if qty < 0:
            raise ValueError("invoiced_quantity cannot be negative")
        if entry.status in EXCLUDED_INVOICE_STATUSES:
            continue
        invoiced += qty

    seen_credit_ids: set[str] = set()
    credited = Decimal("0")
    for entry in credits:
        doc_id = _normalize_doc_id(entry.document_id, label="credit_note")
        if doc_id in seen_credit_ids:
            raise DuplicateBalanceEntryError(f"Duplicate credit note document_id: {doc_id!r}")
        seen_credit_ids.add(doc_id)

        qty = to_decimal(entry.quantity, field_name="credited_quantity")
        if qty < 0:
            raise ValueError("credited_quantity cannot be negative")
        if entry.status in EXCLUDED_CREDIT_STATUSES:
            continue
        credited += qty

    delivered = round_storage(delivered)
    damaged = round_storage(damaged)
    invoiced = round_storage(invoiced)
    credited = round_storage(credited)

    if credited > invoiced:
        raise OverCreditError(
            f"credited_quantity ({credited}) cannot exceed active invoiced_quantity ({invoiced}) for SKU {sku!r}"
        )

    net_delivered = round_storage(delivered - damaged)
    net_invoiced = round_storage(invoiced - credited)

    zero = Decimal("0.0000")
    remaining_to_deliver = max(zero, round_storage(ordered - net_delivered))
    remaining_to_invoice = max(zero, round_storage(ordered - net_invoiced))
    unbilled_delivered = max(zero, round_storage(net_delivered - net_invoiced))

    over_delivered = max(zero, round_storage(net_delivered - ordered))
    over_invoiced = max(zero, round_storage(net_invoiced - ordered))
    over_billed_vs_delivery = max(zero, round_storage(net_invoiced - net_delivered))

    return POItemBalance(
        sku=sku,
        ordered_quantity=ordered,
        delivered_quantity=delivered,
        damaged_quantity=damaged,
        net_delivered_quantity=net_delivered,
        invoiced_quantity=invoiced,
        credited_quantity=credited,
        net_invoiced_quantity=net_invoiced,
        remaining_to_deliver=remaining_to_deliver,
        remaining_to_invoice=remaining_to_invoice,
        unbilled_delivered_quantity=unbilled_delivered,
        over_delivered_quantity=over_delivered,
        over_invoiced_quantity=over_invoiced,
        over_billed_against_delivery_quantity=over_billed_vs_delivery,
    )


def calculate_invoice_net_payable(
    invoice_total: NumericInput,
    credit_notes: Sequence[CreditAmountEntry] = (),
    *,
    currency: str = "INR",
) -> Decimal:
    total = to_decimal(invoice_total, field_name="invoice_total")
    if total < 0:
        raise ValueError("invoice_total cannot be negative")

    seen_credit_ids: set[str] = set()
    credits = Decimal("0")
    for entry in credit_notes:
        doc_id = _normalize_doc_id(entry.document_id, label="credit_note")
        if doc_id in seen_credit_ids:
            raise DuplicateBalanceEntryError(f"Duplicate credit note document_id: {doc_id!r}")
        seen_credit_ids.add(doc_id)

        amt = to_decimal(entry.amount, field_name="credit_amount")
        if amt < 0:
            raise ValueError("credit_amount cannot be negative")
        if entry.status in EXCLUDED_CREDIT_STATUSES:
            continue
        credits += amt

    settled_total = round_currency(total, currency=currency)
    settled_credits = round_currency(credits, currency=currency)
    if settled_credits > settled_total:
        raise OverCreditError(
            f"Total active credits ({settled_credits}) exceed invoice_total ({settled_total})"
        )

    return round_currency(settled_total - settled_credits, currency=currency)


def calculate_po_financial_balance(
    po_total: NumericInput,
    invoices: Sequence[InvoiceAmountEntry] = (),
    credit_notes: Sequence[CreditAmountEntry] = (),
    *,
    currency: str = "INR",
) -> POFinancialBalance:
    ordered = round_currency(to_decimal(po_total, field_name="po_total"), currency=currency)
    if ordered < 0:
        raise ValueError("po_total cannot be negative")

    seen_invoice_ids: set[str] = set()
    invoiced = Decimal("0")
    for entry in invoices:
        doc_id = _normalize_doc_id(entry.document_id, label="invoice")
        if doc_id in seen_invoice_ids:
            raise DuplicateBalanceEntryError(f"Duplicate invoice document_id: {doc_id!r}")
        seen_invoice_ids.add(doc_id)

        amt = to_decimal(entry.amount, field_name="invoice_amount")
        if amt < 0:
            raise ValueError("invoice_amount cannot be negative")
        if entry.status in EXCLUDED_INVOICE_STATUSES:
            continue
        invoiced += amt
    invoiced = round_currency(invoiced, currency=currency)

    seen_credit_ids: set[str] = set()
    credited = Decimal("0")
    for entry in credit_notes:
        doc_id = _normalize_doc_id(entry.document_id, label="credit_note")
        if doc_id in seen_credit_ids:
            raise DuplicateBalanceEntryError(f"Duplicate credit note document_id: {doc_id!r}")
        seen_credit_ids.add(doc_id)

        amt = to_decimal(entry.amount, field_name="credit_amount")
        if amt < 0:
            raise ValueError("credit_amount cannot be negative")
        if entry.status in EXCLUDED_CREDIT_STATUSES:
            continue
        credited += amt
    credited = round_currency(credited, currency=currency)

    if credited > invoiced:
        raise OverCreditError(
            f"Total active credits ({credited}) exceed active invoiced_amount ({invoiced})"
        )

    net_invoiced = round_currency(invoiced - credited, currency=currency)
    zero = round_currency(Decimal("0"), currency=currency)

    return POFinancialBalance(
        ordered_amount=ordered,
        invoiced_amount=invoiced,
        credited_amount=credited,
        net_invoiced_amount=net_invoiced,
        remaining_amount=max(zero, round_currency(ordered - net_invoiced, currency=currency)),
        overbilled_amount=max(zero, round_currency(net_invoiced - ordered, currency=currency)),
    )
