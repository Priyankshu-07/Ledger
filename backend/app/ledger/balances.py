from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.ledger.money import NumericInput, round_currency, round_storage, to_decimal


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


def _sum_non_negative(values: Sequence[NumericInput], *, field_name: str) -> Decimal:
    total = Decimal("0")
    for item in values:
        dec = to_decimal(item, field_name=field_name)
        if dec < 0:
            raise ValueError(f"{field_name} entries cannot be negative")
        total += dec
    return round_storage(total)


def calculate_po_item_balance(
    sku: str,
    ordered_quantity: NumericInput,
    delivered_quantities: Sequence[NumericInput] = (),
    invoiced_quantities: Sequence[NumericInput] = (),
    *,
    damaged_quantities: Sequence[NumericInput] = (),
    credited_quantities: Sequence[NumericInput] = (),
) -> POItemBalance:
    """Compute item-level delivery and billing balances across partial/split documents."""
    ordered = round_storage(to_decimal(ordered_quantity, field_name="ordered_quantity"))
    if ordered <= 0:
        raise ValueError("ordered_quantity must be positive")

    delivered = _sum_non_negative(delivered_quantities, field_name="delivered_quantities")
    damaged = _sum_non_negative(damaged_quantities, field_name="damaged_quantities")
    if damaged > delivered:
        raise ValueError("damaged_quantity cannot exceed delivered_quantity")

    invoiced = _sum_non_negative(invoiced_quantities, field_name="invoiced_quantities")
    credited = _sum_non_negative(credited_quantities, field_name="credited_quantities")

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
    credit_note_totals: Sequence[NumericInput] = (),
    *,
    currency: str = "INR",
) -> Decimal:
    total = to_decimal(invoice_total, field_name="invoice_total")
    if total < 0:
        raise ValueError("invoice_total cannot be negative")

    credits = Decimal("0")
    for cn in credit_note_totals:
        amt = to_decimal(cn, field_name="credit_note_totals")
        if amt < 0:
            raise ValueError("credit_note_totals cannot contain negative values")
        credits += amt

    return round_currency(total - credits, currency=currency)


def calculate_po_financial_balance(
    po_total: NumericInput,
    invoiced_totals: Sequence[NumericInput] = (),
    credit_note_totals: Sequence[NumericInput] = (),
    *,
    currency: str = "INR",
) -> POFinancialBalance:
    ordered = round_currency(to_decimal(po_total, field_name="po_total"), currency=currency)
    if ordered < 0:
        raise ValueError("po_total cannot be negative")

    invoiced = Decimal("0")
    for inv in invoiced_totals:
        amt = to_decimal(inv, field_name="invoiced_totals")
        if amt < 0:
            raise ValueError("invoiced_totals cannot contain negative values")
        invoiced += amt
    invoiced = round_currency(invoiced, currency=currency)

    credited = Decimal("0")
    for cn in credit_note_totals:
        amt = to_decimal(cn, field_name="credit_note_totals")
        if amt < 0:
            raise ValueError("credit_note_totals cannot contain negative values")
        credited += amt
    credited = round_currency(credited, currency=currency)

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
