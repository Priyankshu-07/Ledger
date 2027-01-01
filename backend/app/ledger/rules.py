from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.ledger.money import (
    NumericInput,
    calculate_document_totals,
    calculate_line_amounts,
    normalize_currency_code,
    round_currency,
    round_storage,
    to_decimal,
)


class DiscrepancyCode(StrEnum):
    INVALID_FINANCIAL_VALUE = "INVALID_FINANCIAL_VALUE"
    LINE_CALCULATION_MISMATCH = "LINE_CALCULATION_MISMATCH"
    TAX_CALCULATION_MISMATCH = "TAX_CALCULATION_MISMATCH"
    HEADER_SUBTOTAL_MISMATCH = "HEADER_SUBTOTAL_MISMATCH"
    HEADER_TAX_MISMATCH = "HEADER_TAX_MISMATCH"
    HEADER_TOTAL_MISMATCH = "HEADER_TOTAL_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    UNKNOWN_SKU = "UNKNOWN_SKU"
    PRICE_EXCEEDS_PO = "PRICE_EXCEEDS_PO"
    PRICE_BELOW_PO = "PRICE_BELOW_PO"
    INVOICED_QTY_EXCEEDS_PO = "INVOICED_QTY_EXCEEDS_PO"
    INVOICED_QTY_EXCEEDS_DELIVERED = "INVOICED_QTY_EXCEEDS_DELIVERED"
    SHORT_DELIVERY = "SHORT_DELIVERY"
    TAX_RATE_MISMATCH = "TAX_RATE_MISMATCH"


class DiscrepancySeverity(StrEnum):
    ERROR = "ERROR"
    WARNING = "WARNING"


@dataclass(frozen=True, slots=True)
class POLineSpec:
    sku: str
    unit_price: NumericInput
    ordered_quantity: NumericInput
    tax_rate: NumericInput = Decimal("0")


@dataclass(frozen=True, slots=True)
class InvoiceLineSpec:
    line_number: int
    sku: str
    unit_price: NumericInput
    quantity: NumericInput
    tax_rate: NumericInput = Decimal("0")
    line_subtotal: NumericInput | None = None
    tax_amount: NumericInput | None = None
    line_total: NumericInput | None = None


@dataclass(frozen=True, slots=True)
class InvoiceSpec:
    invoice_number: str
    currency: str
    subtotal: NumericInput
    tax_amount: NumericInput
    total_amount: NumericInput
    lines: Sequence[InvoiceLineSpec]


@dataclass(frozen=True, slots=True)
class Discrepancy:
    code: DiscrepancyCode
    severity: DiscrepancySeverity
    message: str
    line_number: int | None = None
    sku: str | None = None
    expected: Decimal | str | None = None
    actual: Decimal | str | None = None
    variance: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ValidationReport:
    is_valid: bool
    discrepancies: tuple[Discrepancy, ...]
    total_overbilling: Decimal
    total_variance: Decimal


def validate_invoice_line_math(
    line: InvoiceLineSpec,
    *,
    currency: str = "INR",
) -> list[Discrepancy]:
    discrepancies: list[Discrepancy] = []

    try:
        qty = to_decimal(line.quantity, field_name="quantity")
        unit_price = to_decimal(line.unit_price, field_name="unit_price")
        tax_rate = to_decimal(line.tax_rate, field_name="tax_rate")
    except (TypeError, ValueError) as exc:
        return [
            Discrepancy(
                code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                severity=DiscrepancySeverity.ERROR,
                message=str(exc),
                line_number=line.line_number,
                sku=line.sku,
            )
        ]

    if qty <= 0 or unit_price < 0 or tax_rate < 0 or tax_rate > Decimal("100"):
        return [
            Discrepancy(
                code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                severity=DiscrepancySeverity.ERROR,
                message="Line requires positive quantity, non-negative price, and 0..100 tax_rate",
                line_number=line.line_number,
                sku=line.sku,
            )
        ]

    expected = calculate_line_amounts(qty, unit_price, tax_rate, currency=currency)

    if line.line_subtotal is not None:
        actual_sub = round_currency(
            to_decimal(line.line_subtotal, field_name="line_subtotal"),
            currency=currency,
        )
        if actual_sub != expected.line_subtotal:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.LINE_CALCULATION_MISMATCH,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"Line {line.line_number} subtotal mismatch",
                    line_number=line.line_number,
                    sku=line.sku,
                    expected=expected.line_subtotal,
                    actual=actual_sub,
                    variance=actual_sub - expected.line_subtotal,
                )
            )

    if line.tax_amount is not None:
        actual_tax = round_currency(
            to_decimal(line.tax_amount, field_name="tax_amount"),
            currency=currency,
        )
        if actual_tax != expected.tax_amount:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.TAX_CALCULATION_MISMATCH,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"Line {line.line_number} tax amount mismatch",
                    line_number=line.line_number,
                    sku=line.sku,
                    expected=expected.tax_amount,
                    actual=actual_tax,
                    variance=actual_tax - expected.tax_amount,
                )
            )

    if line.line_total is not None:
        actual_total = round_currency(
            to_decimal(line.line_total, field_name="line_total"),
            currency=currency,
        )
        if actual_total != expected.line_total:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.LINE_CALCULATION_MISMATCH,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"Line {line.line_number} total mismatch",
                    line_number=line.line_number,
                    sku=line.sku,
                    expected=expected.line_total,
                    actual=actual_total,
                    variance=actual_total - expected.line_total,
                )
            )

    return discrepancies


def validate_invoice_header_math(invoice: InvoiceSpec) -> list[Discrepancy]:
    currency = normalize_currency_code(invoice.currency)
    discrepancies: list[Discrepancy] = []
    computed_lines = []

    for line in invoice.lines:
        line_issues = validate_invoice_line_math(line, currency=currency)
        discrepancies.extend(line_issues)
        if not any(d.code == DiscrepancyCode.INVALID_FINANCIAL_VALUE for d in line_issues):
            computed_lines.append(
                calculate_line_amounts(
                    line.quantity,
                    line.unit_price,
                    line.tax_rate,
                    currency=currency,
                )
            )

    if len(computed_lines) != len(invoice.lines):
        return discrepancies

    expected = calculate_document_totals(computed_lines, currency=currency)
    actual_sub = round_currency(to_decimal(invoice.subtotal, field_name="subtotal"), currency=currency)
    actual_tax = round_currency(to_decimal(invoice.tax_amount, field_name="tax_amount"), currency=currency)
    actual_total = round_currency(
        to_decimal(invoice.total_amount, field_name="total_amount"),
        currency=currency,
    )

    if actual_sub != expected.subtotal:
        discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.HEADER_SUBTOTAL_MISMATCH,
                severity=DiscrepancySeverity.ERROR,
                message="Invoice subtotal does not equal sum of line subtotals",
                expected=expected.subtotal,
                actual=actual_sub,
                variance=actual_sub - expected.subtotal,
            )
        )
    if actual_tax != expected.tax_amount:
        discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.HEADER_TAX_MISMATCH,
                severity=DiscrepancySeverity.ERROR,
                message="Invoice tax total does not equal sum of line taxes",
                expected=expected.tax_amount,
                actual=actual_tax,
                variance=actual_tax - expected.tax_amount,
            )
        )
    if actual_total != expected.total_amount:
        discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.HEADER_TOTAL_MISMATCH,
                severity=DiscrepancySeverity.ERROR,
                message="Invoice grand total does not equal subtotal plus tax",
                expected=expected.total_amount,
                actual=actual_total,
                variance=actual_total - expected.total_amount,
            )
        )

    return discrepancies


def detect_short_deliveries(
    po_lines: Sequence[POLineSpec],
    delivered_by_sku: Mapping[str, NumericInput],
) -> list[Discrepancy]:
    discrepancies: list[Discrepancy] = []
    for po_line in po_lines:
        ordered = round_storage(to_decimal(po_line.ordered_quantity, field_name="ordered_quantity"))
        delivered = round_storage(
            to_decimal(delivered_by_sku.get(po_line.sku, Decimal("0")), field_name="delivered_quantity")
        )
        if delivered < ordered:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.SHORT_DELIVERY,
                    severity=DiscrepancySeverity.WARNING,
                    message=f"Short delivery for SKU {po_line.sku}",
                    sku=po_line.sku,
                    expected=ordered,
                    actual=delivered,
                    variance=delivered - ordered,
                )
            )
    return discrepancies


def reconcile_invoice_against_po(
    invoice: InvoiceSpec,
    po_lines: Sequence[POLineSpec],
    *,
    po_currency: str = "INR",
    delivered_by_sku: Mapping[str, NumericInput] | None = None,
    previously_invoiced_by_sku: Mapping[str, NumericInput] | None = None,
) -> ValidationReport:
    """Run deterministic financial checks for an invoice against PO and deliveries."""
    inv_currency = normalize_currency_code(invoice.currency)
    expected_currency = normalize_currency_code(po_currency)

    discrepancies = validate_invoice_header_math(invoice)
    zero = round_currency(Decimal("0"), currency=inv_currency)
    total_overbilling = zero
    total_variance = zero

    if inv_currency != expected_currency:
        discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.CURRENCY_MISMATCH,
                severity=DiscrepancySeverity.ERROR,
                message=f"Invoice currency {inv_currency} does not match PO currency {expected_currency}",
                expected=expected_currency,
                actual=inv_currency,
            )
        )
        return ValidationReport(
            is_valid=False,
            discrepancies=tuple(discrepancies),
            total_overbilling=zero,
            total_variance=zero,
        )

    po_by_sku = {line.sku: line for line in po_lines}
    cumulative_invoiced: dict[str, Decimal] = {}
    if previously_invoiced_by_sku:
        for sku, qty in previously_invoiced_by_sku.items():
            cumulative_invoiced[sku] = round_storage(to_decimal(qty, field_name="previously_invoiced_qty"))

    for line in invoice.lines:
        po_line = po_by_sku.get(line.sku)
        if po_line is None:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.UNKNOWN_SKU,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"SKU {line.sku} is not present on the purchase order",
                    line_number=line.line_number,
                    sku=line.sku,
                )
            )
            continue

        try:
            inv_qty = round_storage(to_decimal(line.quantity, field_name="quantity"))
            inv_price = to_decimal(line.unit_price, field_name="unit_price")
            inv_tax_rate = to_decimal(line.tax_rate, field_name="tax_rate")
        except (TypeError, ValueError):
            continue

        if inv_qty <= 0 or inv_price < 0:
            continue

        po_price = to_decimal(po_line.unit_price, field_name="po_unit_price")
        po_qty = round_storage(to_decimal(po_line.ordered_quantity, field_name="ordered_quantity"))
        po_tax_rate = to_decimal(po_line.tax_rate, field_name="po_tax_rate")

        # 1. Price comparison
        if inv_price != po_price:
            price_diff = inv_price - po_price
            line_price_variance = round_currency(price_diff * inv_qty, currency=inv_currency)
            total_variance += line_price_variance
            if inv_price > po_price:
                total_overbilling += line_price_variance
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.PRICE_EXCEEDS_PO,
                        severity=DiscrepancySeverity.ERROR,
                        message=f"Unit price for SKU {line.sku} exceeds PO unit price",
                        line_number=line.line_number,
                        sku=line.sku,
                        expected=round_currency(po_price, currency=inv_currency),
                        actual=round_currency(inv_price, currency=inv_currency),
                        variance=line_price_variance,
                    )
                )
            else:
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.PRICE_BELOW_PO,
                        severity=DiscrepancySeverity.WARNING,
                        message=f"Unit price for SKU {line.sku} is below PO unit price",
                        line_number=line.line_number,
                        sku=line.sku,
                        expected=round_currency(po_price, currency=inv_currency),
                        actual=round_currency(inv_price, currency=inv_currency),
                        variance=line_price_variance,
                    )
                )

        # 2. Tax rate comparison
        if inv_tax_rate != po_tax_rate:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.TAX_RATE_MISMATCH,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"Tax rate for SKU {line.sku} does not match PO tax rate",
                    line_number=line.line_number,
                    sku=line.sku,
                    expected=po_tax_rate,
                    actual=inv_tax_rate,
                    variance=inv_tax_rate - po_tax_rate,
                )
            )

        # 3. Cumulative quantity vs PO quantity (supports split invoices)
        prev_qty = cumulative_invoiced.get(line.sku, Decimal("0.0000"))
        new_cumulative_qty = round_storage(prev_qty + inv_qty)
        cumulative_invoiced[line.sku] = new_cumulative_qty

        if new_cumulative_qty > po_qty:
            # Count only the portion pushed over the PO limit by this line.
            prior_excess = max(Decimal("0.0000"), prev_qty - po_qty)
            new_excess = new_cumulative_qty - po_qty
            incremental_excess = new_excess - prior_excess
            qty_overbilling = round_currency(incremental_excess * po_price, currency=inv_currency)
            total_overbilling += qty_overbilling
            total_variance += qty_overbilling

            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.INVOICED_QTY_EXCEEDS_PO,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"Cumulative invoiced quantity for SKU {line.sku} exceeds PO quantity",
                    line_number=line.line_number,
                    sku=line.sku,
                    expected=po_qty,
                    actual=new_cumulative_qty,
                    variance=new_cumulative_qty - po_qty,
                )
            )

        # 4. Cumulative quantity vs delivered quantity (supports partial deliveries)
        if delivered_by_sku is not None:
            delivered_qty = round_storage(
                to_decimal(
                    delivered_by_sku.get(line.sku, Decimal("0")),
                    field_name="delivered_quantity",
                )
            )
            if new_cumulative_qty > delivered_qty:
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED,
                        severity=DiscrepancySeverity.ERROR,
                        message=f"Invoiced quantity for SKU {line.sku} exceeds delivered quantity",
                        line_number=line.line_number,
                        sku=line.sku,
                        expected=delivered_qty,
                        actual=new_cumulative_qty,
                        variance=new_cumulative_qty - delivered_qty,
                    )
                )

    has_errors = any(d.severity == DiscrepancySeverity.ERROR for d in discrepancies)
    return ValidationReport(
        is_valid=not has_errors,
        discrepancies=tuple(discrepancies),
        total_overbilling=round_currency(total_overbilling, currency=inv_currency),
        total_variance=round_currency(total_variance, currency=inv_currency),
    )
