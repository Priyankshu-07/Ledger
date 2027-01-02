from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum

from app.ledger.money import (
    NumericInput,
    UnsupportedCurrencyError,
    calculate_document_totals,
    calculate_line_amounts,
    calculate_raw_line_subtotal,
    calculate_raw_tax,
    normalize_currency_code,
    round_currency,
    round_storage,
    to_decimal,
)


class DiscrepancyCode(StrEnum):
    INVALID_FINANCIAL_VALUE = "INVALID_FINANCIAL_VALUE"
    EMPTY_INVOICE = "EMPTY_INVOICE"
    LINE_CALCULATION_MISMATCH = "LINE_CALCULATION_MISMATCH"
    TAX_CALCULATION_MISMATCH = "TAX_CALCULATION_MISMATCH"
    HEADER_SUBTOTAL_MISMATCH = "HEADER_SUBTOTAL_MISMATCH"
    HEADER_TAX_MISMATCH = "HEADER_TAX_MISMATCH"
    HEADER_TOTAL_MISMATCH = "HEADER_TOTAL_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    UNKNOWN_SKU = "UNKNOWN_SKU"
    AMBIGUOUS_PO_LINE_MATCH = "AMBIGUOUS_PO_LINE_MATCH"
    PRICE_EXCEEDS_PO = "PRICE_EXCEEDS_PO"
    PRICE_BELOW_PO = "PRICE_BELOW_PO"
    INVOICED_QTY_EXCEEDS_PO = "INVOICED_QTY_EXCEEDS_PO"
    INVOICED_QTY_EXCEEDS_DELIVERED = "INVOICED_QTY_EXCEEDS_DELIVERED"
    QUANTITY_UNDERBILLED = "QUANTITY_UNDERBILLED"
    DELIVERY_PENDING = "DELIVERY_PENDING"
    PARTIAL_DELIVERY = "PARTIAL_DELIVERY"
    CONFIRMED_DELIVERY_SHORTAGE = "CONFIRMED_DELIVERY_SHORTAGE"
    TAX_RATE_MISMATCH = "TAX_RATE_MISMATCH"


class DiscrepancySeverity(StrEnum):
    ERROR = "ERROR"
    WARNING = "WARNING"


class DeliveryState(StrEnum):
    DELIVERY_PENDING = "DELIVERY_PENDING"
    PARTIAL_DELIVERY = "PARTIAL_DELIVERY"
    CONFIRMED_DELIVERY_SHORTAGE = "CONFIRMED_DELIVERY_SHORTAGE"
    DELIVERED_IN_FULL = "DELIVERED_IN_FULL"
    OVER_DELIVERED = "OVER_DELIVERED"


@dataclass(frozen=True, slots=True)
class POLineSpec:
    sku: str
    unit_price: NumericInput
    ordered_quantity: NumericInput
    tax_rate: NumericInput = Decimal("0")
    line_number: int | None = None
    po_line_id: str | None = None

    def key(self, fallback_index: int) -> str:
        if self.po_line_id is not None:
            return self.po_line_id
        if self.line_number is not None:
            return f"{self.sku}#L{self.line_number}"
        return f"{self.sku}#{fallback_index}"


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
    po_line_id: str | None = None
    po_line_number: int | None = None


@dataclass(frozen=True, slots=True)
class InvoiceSpec:
    invoice_number: str
    currency: str
    subtotal: NumericInput
    tax_amount: NumericInput
    total_amount: NumericInput
    lines: Sequence[InvoiceLineSpec]
    is_final_invoice: bool = False


@dataclass(frozen=True, slots=True)
class DeliveryStatusSpec:
    """Delivery state input for a PO line.

    received_quantity is gross received; damaged_quantity is the damaged subset
    included inside received_quantity, so net_delivered = received - damaged.
    """

    sku: str
    received_quantity: NumericInput = Decimal("0")
    damaged_quantity: NumericInput = Decimal("0")
    is_final_delivery: bool = False
    expected_delivery_date: date | None = None
    has_delivery_receipt: bool = True
    po_line_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryAssessment:
    sku: str
    state: DeliveryState
    ordered_quantity: Decimal
    received_quantity: Decimal
    damaged_quantity: Decimal
    net_delivered_quantity: Decimal
    pending_quantity: Decimal
    shortage_quantity: Decimal
    is_overdue: bool = False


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
    """Deterministic financial validation output.

    Summary accounting methodology (no double counting, no silent netting):
    - Each invoice line's quantity is partitioned into disjoint portions:
      within_po_qty = min(inv_qty, remaining_po_qty) and excess_po_qty = inv_qty - within_po_qty.
    - price_overbilling / price_underbilling measure (inv_price - po_price) * within_po_qty.
    - quantity_overbilling measures excess_po_qty * inv_price (actual billed price on
      unauthorized units, so a cheaper unit price never overstates excess-qty exposure).
    - tax_overbilling / tax_underbilling compare actual line tax against expected tax
      for the authorized PO portion at the PO price and PO tax rate.
    - total_overbilling = price_overbilling + quantity_overbilling + tax_overbilling.
    - total_underbilling = price_underbilling + quantity_underbilling + tax_underbilling.
    - total_variance = total_overbilling - total_underbilling (gross totals stay separate).
    - undelivered_billed_amount tracks exposure on units within PO quantity that exceed
      net undamaged delivery, valued at min(inv_price, po_price) so unit-price premiums
      already counted in price_overbilling are not counted twice.
    """

    is_valid: bool
    discrepancies: tuple[Discrepancy, ...]
    total_overbilling: Decimal
    total_variance: Decimal
    price_overbilling: Decimal = Decimal("0")
    quantity_overbilling: Decimal = Decimal("0")
    tax_overbilling: Decimal = Decimal("0")
    price_underbilling: Decimal = Decimal("0")
    quantity_underbilling: Decimal = Decimal("0")
    tax_underbilling: Decimal = Decimal("0")
    total_underbilling: Decimal = Decimal("0")
    undelivered_billed_amount: Decimal = Decimal("0")
    delivery_assessments: dict[str, DeliveryAssessment] = field(default_factory=dict)


def classify_delivery_state(
    sku: str,
    ordered_quantity: NumericInput,
    delivery: DeliveryStatusSpec | None,
    *,
    as_of_date: date | None = None,
) -> DeliveryAssessment:
    """Classify fulfilment into pending, partial, confirmed shortage, full, or over-delivered."""
    ordered = round_storage(to_decimal(ordered_quantity, field_name="ordered_quantity"))
    if ordered <= 0:
        raise ValueError("ordered_quantity must be positive")

    zero = Decimal("0.0000")
    if delivery is None:
        return DeliveryAssessment(
            sku=sku,
            state=DeliveryState.DELIVERY_PENDING,
            ordered_quantity=ordered,
            received_quantity=zero,
            damaged_quantity=zero,
            net_delivered_quantity=zero,
            pending_quantity=ordered,
            shortage_quantity=zero,
            is_overdue=False,
        )

    received = round_storage(to_decimal(delivery.received_quantity, field_name="received_quantity"))
    damaged = round_storage(to_decimal(delivery.damaged_quantity, field_name="damaged_quantity"))
    if received < 0 or damaged < 0:
        raise ValueError("received_quantity and damaged_quantity cannot be negative")
    if damaged > received:
        raise ValueError("damaged_quantity cannot exceed received_quantity")

    net_delivered = round_storage(received - damaged)
    is_overdue = bool(
        delivery.expected_delivery_date is not None
        and as_of_date is not None
        and as_of_date > delivery.expected_delivery_date
    )

    if net_delivered == ordered:
        return DeliveryAssessment(
            sku=sku,
            state=DeliveryState.DELIVERED_IN_FULL,
            ordered_quantity=ordered,
            received_quantity=received,
            damaged_quantity=damaged,
            net_delivered_quantity=net_delivered,
            pending_quantity=zero,
            shortage_quantity=zero,
            is_overdue=False,
        )

    if net_delivered > ordered:
        return DeliveryAssessment(
            sku=sku,
            state=DeliveryState.OVER_DELIVERED,
            ordered_quantity=ordered,
            received_quantity=received,
            damaged_quantity=damaged,
            net_delivered_quantity=net_delivered,
            pending_quantity=zero,
            shortage_quantity=zero,
            is_overdue=False,
        )

    remaining = round_storage(ordered - net_delivered)

    if net_delivered == zero:
        if delivery.is_final_delivery:
            return DeliveryAssessment(
                sku=sku,
                state=DeliveryState.CONFIRMED_DELIVERY_SHORTAGE,
                ordered_quantity=ordered,
                received_quantity=received,
                damaged_quantity=damaged,
                net_delivered_quantity=zero,
                pending_quantity=zero,
                shortage_quantity=ordered,
                is_overdue=is_overdue,
            )
        return DeliveryAssessment(
            sku=sku,
            state=DeliveryState.DELIVERY_PENDING,
            ordered_quantity=ordered,
            received_quantity=received,
            damaged_quantity=damaged,
            net_delivered_quantity=zero,
            pending_quantity=ordered,
            shortage_quantity=zero,
            is_overdue=is_overdue,
        )

    # 0 < net_delivered < ordered: confirmed shortage only when closed/final or past due date.
    if delivery.is_final_delivery or is_overdue:
        return DeliveryAssessment(
            sku=sku,
            state=DeliveryState.CONFIRMED_DELIVERY_SHORTAGE,
            ordered_quantity=ordered,
            received_quantity=received,
            damaged_quantity=damaged,
            net_delivered_quantity=net_delivered,
            pending_quantity=zero,
            shortage_quantity=remaining,
            is_overdue=is_overdue,
        )

    return DeliveryAssessment(
        sku=sku,
        state=DeliveryState.PARTIAL_DELIVERY,
        ordered_quantity=ordered,
        received_quantity=received,
        damaged_quantity=damaged,
        net_delivered_quantity=net_delivered,
        pending_quantity=remaining,
        shortage_quantity=zero,
        is_overdue=False,
    )


def evaluate_deliveries(
    po_lines: Sequence[POLineSpec],
    deliveries: Mapping[str, DeliveryStatusSpec] | Sequence[DeliveryStatusSpec],
    *,
    as_of_date: date | None = None,
) -> list[Discrepancy]:
    """Produce delivery status discrepancies without conflating pending/partial with shortage."""
    delivery_map = _index_deliveries(deliveries)
    discrepancies: list[Discrepancy] = []

    for idx, po_line in enumerate(po_lines):
        spec = _lookup_delivery(po_line, delivery_map)
        assessment = classify_delivery_state(
            po_line.sku,
            po_line.ordered_quantity,
            spec,
            as_of_date=as_of_date,
        )
        if assessment.state == DeliveryState.DELIVERY_PENDING:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.DELIVERY_PENDING,
                    severity=DiscrepancySeverity.WARNING,
                    message=f"Delivery pending for SKU {po_line.sku}",
                    line_number=po_line.line_number,
                    sku=po_line.sku,
                    expected=assessment.ordered_quantity,
                    actual=assessment.net_delivered_quantity,
                    variance=assessment.net_delivered_quantity - assessment.ordered_quantity,
                )
            )
        elif assessment.state == DeliveryState.PARTIAL_DELIVERY:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.PARTIAL_DELIVERY,
                    severity=DiscrepancySeverity.WARNING,
                    message=f"Partial delivery received for SKU {po_line.sku}; remaining shipment expected",
                    line_number=po_line.line_number,
                    sku=po_line.sku,
                    expected=assessment.ordered_quantity,
                    actual=assessment.net_delivered_quantity,
                    variance=assessment.net_delivered_quantity - assessment.ordered_quantity,
                )
            )
        elif assessment.state == DeliveryState.CONFIRMED_DELIVERY_SHORTAGE:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.CONFIRMED_DELIVERY_SHORTAGE,
                    severity=DiscrepancySeverity.ERROR,
                    message=f"Confirmed delivery shortage for SKU {po_line.sku}",
                    line_number=po_line.line_number,
                    sku=po_line.sku,
                    expected=assessment.ordered_quantity,
                    actual=assessment.net_delivered_quantity,
                    variance=assessment.net_delivered_quantity - assessment.ordered_quantity,
                )
            )

    return discrepancies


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

    try:
        expected = calculate_line_amounts(qty, unit_price, tax_rate, currency=currency)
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

    if line.line_subtotal is not None:
        try:
            actual_sub = round_currency(
                to_decimal(line.line_subtotal, field_name="line_subtotal"),
                currency=currency,
            )
        except (TypeError, ValueError) as exc:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                    severity=DiscrepancySeverity.ERROR,
                    message=str(exc),
                    line_number=line.line_number,
                    sku=line.sku,
                )
            )
        else:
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
        try:
            actual_tax = round_currency(
                to_decimal(line.tax_amount, field_name="tax_amount"),
                currency=currency,
            )
        except (TypeError, ValueError) as exc:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                    severity=DiscrepancySeverity.ERROR,
                    message=str(exc),
                    line_number=line.line_number,
                    sku=line.sku,
                )
            )
        else:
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
        try:
            actual_total = round_currency(
                to_decimal(line.line_total, field_name="line_total"),
                currency=currency,
            )
        except (TypeError, ValueError) as exc:
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                    severity=DiscrepancySeverity.ERROR,
                    message=str(exc),
                    line_number=line.line_number,
                    sku=line.sku,
                )
            )
        else:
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
    try:
        currency = normalize_currency_code(invoice.currency)
        round_currency(Decimal("0"), currency=currency)
    except (TypeError, ValueError, UnsupportedCurrencyError) as exc:
        return [
            Discrepancy(
                code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                severity=DiscrepancySeverity.ERROR,
                message=str(exc),
            )
        ]

    if not invoice.lines:
        return [
            Discrepancy(
                code=DiscrepancyCode.EMPTY_INVOICE,
                severity=DiscrepancySeverity.ERROR,
                message="Invoice must contain at least one line item",
            )
        ]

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

    try:
        actual_sub = round_currency(
            to_decimal(invoice.subtotal, field_name="subtotal"),
            currency=currency,
        )
        actual_tax = round_currency(
            to_decimal(invoice.tax_amount, field_name="tax_amount"),
            currency=currency,
        )
        actual_total = round_currency(
            to_decimal(invoice.total_amount, field_name="total_amount"),
            currency=currency,
        )
    except (TypeError, ValueError) as exc:
        discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                severity=DiscrepancySeverity.ERROR,
                message=str(exc),
            )
        )
        return discrepancies

    if actual_sub < 0 or actual_tax < 0 or actual_total < 0:
        discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                severity=DiscrepancySeverity.ERROR,
                message="Invoice header amounts cannot be negative",
            )
        )
        return discrepancies

    expected = calculate_document_totals(computed_lines, currency=currency)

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


def _index_deliveries(
    deliveries: Mapping[str, DeliveryStatusSpec] | Sequence[DeliveryStatusSpec],
) -> dict[str, DeliveryStatusSpec]:
    if isinstance(deliveries, Mapping):
        return dict(deliveries)
    indexed: dict[str, DeliveryStatusSpec] = {}
    for spec in deliveries:
        key = spec.po_line_id if spec.po_line_id is not None else spec.sku
        if key in indexed:
            raise ValueError(f"Duplicate delivery status entry for {key!r}")
        indexed[key] = spec
    return indexed


def _norm_sku(sku: str) -> str:
    return sku.strip().upper()


def _lookup_delivery(
    po_line: POLineSpec,
    delivery_map: Mapping[str, DeliveryStatusSpec],
) -> DeliveryStatusSpec | None:
    if po_line.po_line_id is not None and po_line.po_line_id in delivery_map:
        return delivery_map[po_line.po_line_id]
    if po_line.sku in delivery_map:
        return delivery_map[po_line.sku]
    return delivery_map.get(_norm_sku(po_line.sku))


def _resolve_po_line(
    inv_line: InvoiceLineSpec,
    po_by_id: Mapping[str, tuple[str, POLineSpec]],
    po_by_line_number: Mapping[int, tuple[str, POLineSpec]],
    po_by_sku: Mapping[str, list[tuple[str, POLineSpec]]],
) -> tuple[tuple[str, POLineSpec] | None, Discrepancy | None]:
    norm_inv_sku = _norm_sku(inv_line.sku)

    if inv_line.po_line_id is not None:
        matched = po_by_id.get(inv_line.po_line_id)
        if matched is None:
            return None, Discrepancy(
                code=DiscrepancyCode.UNKNOWN_SKU,
                severity=DiscrepancySeverity.ERROR,
                message=f"PO line ID {inv_line.po_line_id!r} not found on purchase order",
                line_number=inv_line.line_number,
                sku=inv_line.sku,
            )
        if _norm_sku(matched[1].sku) != norm_inv_sku:
            return None, Discrepancy(
                code=DiscrepancyCode.UNKNOWN_SKU,
                severity=DiscrepancySeverity.ERROR,
                message=f"Invoice SKU {inv_line.sku!r} does not match referenced PO line SKU {matched[1].sku!r}",
                line_number=inv_line.line_number,
                sku=inv_line.sku,
                expected=matched[1].sku,
                actual=inv_line.sku,
            )
        return matched, None

    if inv_line.po_line_number is not None:
        matched = po_by_line_number.get(inv_line.po_line_number)
        if matched is None or _norm_sku(matched[1].sku) != norm_inv_sku:
            return None, Discrepancy(
                code=DiscrepancyCode.UNKNOWN_SKU,
                severity=DiscrepancySeverity.ERROR,
                message=f"PO line number {inv_line.po_line_number} with SKU {inv_line.sku!r} not found",
                line_number=inv_line.line_number,
                sku=inv_line.sku,
            )
        return matched, None

    candidates = po_by_sku.get(norm_inv_sku, [])
    if not candidates:
        return None, Discrepancy(
            code=DiscrepancyCode.UNKNOWN_SKU,
            severity=DiscrepancySeverity.ERROR,
            message=f"SKU {inv_line.sku} is not present on the purchase order",
            line_number=inv_line.line_number,
            sku=inv_line.sku,
        )
    if len(candidates) > 1:
        return None, Discrepancy(
            code=DiscrepancyCode.AMBIGUOUS_PO_LINE_MATCH,
            severity=DiscrepancySeverity.ERROR,
            message=(
                f"Multiple PO lines share SKU {inv_line.sku!r}; provide po_line_id or po_line_number to match unambiguously"
            ),
            line_number=inv_line.line_number,
            sku=inv_line.sku,
        )
    return candidates[0], None


def reconcile_invoice_against_po(
    invoice: InvoiceSpec,
    po_lines: Sequence[POLineSpec],
    *,
    po_currency: str = "INR",
    deliveries: Mapping[str, DeliveryStatusSpec] | Sequence[DeliveryStatusSpec] | None = None,
    previously_invoiced_by_line: Mapping[str, NumericInput] | None = None,
    as_of_date: date | None = None,
) -> ValidationReport:
    """Run deterministic financial checks for an invoice against PO and delivery state."""
    discrepancies = validate_invoice_header_math(invoice)

    try:
        inv_currency = normalize_currency_code(invoice.currency)
        expected_currency = normalize_currency_code(po_currency)
        zero = round_currency(Decimal("0"), currency=inv_currency)
        round_currency(Decimal("0"), currency=expected_currency)
    except (TypeError, ValueError, UnsupportedCurrencyError) as exc:
        if not any(d.code == DiscrepancyCode.INVALID_FINANCIAL_VALUE for d in discrepancies):
            discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                    severity=DiscrepancySeverity.ERROR,
                    message=str(exc),
                )
            )
        return ValidationReport(
            is_valid=False,
            discrepancies=tuple(discrepancies),
            total_overbilling=Decimal("0"),
            total_variance=Decimal("0"),
        )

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
            price_overbilling=zero,
            quantity_overbilling=zero,
            tax_overbilling=zero,
            price_underbilling=zero,
            quantity_underbilling=zero,
            tax_underbilling=zero,
            total_underbilling=zero,
            undelivered_billed_amount=zero,
        )

    po_by_id: dict[str, tuple[str, POLineSpec]] = {}
    po_by_line_number: dict[int, tuple[str, POLineSpec]] = {}
    po_by_sku: dict[str, list[tuple[str, POLineSpec]]] = defaultdict(list)
    po_entries: list[tuple[str, POLineSpec]] = []

    for idx, po_line in enumerate(po_lines):
        key = po_line.key(idx)
        entry = (key, po_line)
        po_entries.append(entry)
        if po_line.po_line_id is not None:
            if po_line.po_line_id in po_by_id:
                raise ValueError(f"Duplicate po_line_id on PO: {po_line.po_line_id!r}")
            po_by_id[po_line.po_line_id] = entry
        if po_line.line_number is not None:
            if po_line.line_number in po_by_line_number:
                raise ValueError(f"Duplicate line_number on PO: {po_line.line_number}")
            po_by_line_number[po_line.line_number] = entry
        po_by_sku[_norm_sku(po_line.sku)].append(entry)

    delivery_map = _index_deliveries(deliveries) if deliveries is not None else None
    delivery_assessments: dict[str, DeliveryAssessment] = {}
    emitted_delivery_state_keys: set[str] = set()

    cumulative_invoiced: dict[str, Decimal] = {}
    if previously_invoiced_by_line:
        for key, qty in previously_invoiced_by_line.items():
            cumulative_invoiced[key] = round_storage(
                to_decimal(qty, field_name="previously_invoiced_qty")
            )

    price_overbilling = zero
    quantity_overbilling = zero
    tax_overbilling = zero
    price_underbilling = zero
    quantity_underbilling = zero
    tax_underbilling = zero
    undelivered_billed_amount = zero

    for line in invoice.lines:
        resolved, match_error = _resolve_po_line(line, po_by_id, po_by_line_number, po_by_sku)
        if match_error is not None:
            discrepancies.append(match_error)
            continue
        assert resolved is not None
        po_key, po_line = resolved

        try:
            inv_qty = round_storage(to_decimal(line.quantity, field_name="quantity"))
            inv_price = to_decimal(line.unit_price, field_name="unit_price")
            inv_tax_rate = to_decimal(line.tax_rate, field_name="tax_rate")
        except (TypeError, ValueError):
            continue

        if inv_qty <= 0 or inv_price < 0 or inv_tax_rate < 0 or inv_tax_rate > Decimal("100"):
            continue

        po_price = to_decimal(po_line.unit_price, field_name="po_unit_price")
        po_qty = round_storage(to_decimal(po_line.ordered_quantity, field_name="ordered_quantity"))
        po_tax_rate = to_decimal(po_line.tax_rate, field_name="po_tax_rate")

        # Look up cumulative invoiced quantity by PO line key (falling back to SKU for unique lines).
        norm_po_sku = _norm_sku(po_line.sku)
        if po_key in cumulative_invoiced:
            prev_qty = cumulative_invoiced[po_key]
        elif len(po_by_sku[norm_po_sku]) == 1 and po_line.sku in cumulative_invoiced:
            prev_qty = cumulative_invoiced[po_line.sku]
        elif len(po_by_sku[norm_po_sku]) == 1 and norm_po_sku in cumulative_invoiced:
            prev_qty = cumulative_invoiced[norm_po_sku]
        else:
            prev_qty = Decimal("0.0000")

        new_cumulative_qty = round_storage(prev_qty + inv_qty)
        cumulative_invoiced[po_key] = new_cumulative_qty

        remaining_po_before = max(Decimal("0.0000"), round_storage(po_qty - prev_qty))
        within_po_qty = min(inv_qty, remaining_po_before)
        excess_po_qty = round_storage(inv_qty - within_po_qty)

        # 1. Price comparison (within authorized PO quantity so excess units are not double-counted)
        if inv_price != po_price:
            price_diff = inv_price - po_price
            price_var_within_po = round_currency(price_diff * within_po_qty, currency=inv_currency)
            if inv_price > po_price:
                price_overbilling += price_var_within_po
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.PRICE_EXCEEDS_PO,
                        severity=DiscrepancySeverity.ERROR,
                        message=f"Unit price for SKU {line.sku} exceeds PO unit price",
                        line_number=line.line_number,
                        sku=line.sku,
                        expected=round_currency(po_price, currency=inv_currency),
                        actual=round_currency(inv_price, currency=inv_currency),
                        variance=price_var_within_po,
                    )
                )
            else:
                price_underbilling += abs(price_var_within_po)
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.PRICE_BELOW_PO,
                        severity=DiscrepancySeverity.WARNING,
                        message=f"Unit price for SKU {line.sku} is below PO unit price",
                        line_number=line.line_number,
                        sku=line.sku,
                        expected=round_currency(po_price, currency=inv_currency),
                        actual=round_currency(inv_price, currency=inv_currency),
                        variance=price_var_within_po,
                    )
                )

        # 2. Quantity exceeding PO (valued at actual billed unit price)
        if excess_po_qty > 0:
            qty_over_amt = round_currency(excess_po_qty * inv_price, currency=inv_currency)
            quantity_overbilling += qty_over_amt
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

        # 3. Tax rate and tax exposure comparison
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

        if line.tax_amount is not None:
            try:
                actual_line_tax = round_currency(
                    to_decimal(line.tax_amount, field_name="tax_amount"),
                    currency=inv_currency,
                )
            except (TypeError, ValueError):
                actual_line_tax = round_currency(
                    calculate_raw_tax(
                        calculate_raw_line_subtotal(inv_qty, inv_price),
                        inv_tax_rate,
                    ),
                    currency=inv_currency,
                )
        else:
            actual_line_tax = round_currency(
                calculate_raw_tax(
                    calculate_raw_line_subtotal(inv_qty, inv_price),
                    inv_tax_rate,
                ),
                currency=inv_currency,
            )

        expected_po_tax = round_currency(
            calculate_raw_tax(
                calculate_raw_line_subtotal(within_po_qty, po_price, allow_zero_qty=True),
                po_tax_rate,
            ),
            currency=inv_currency,
        )
        tax_diff = actual_line_tax - expected_po_tax
        if tax_diff > 0:
            tax_overbilling += tax_diff
        elif tax_diff < 0:
            tax_underbilling += abs(tax_diff)

        # 4. Delivery comparison (pending vs partial vs confirmed shortage)
        if delivery_map is not None:
            delivery_spec = _lookup_delivery(po_line, delivery_map)
            try:
                assessment = classify_delivery_state(
                    po_line.sku,
                    po_qty,
                    delivery_spec,
                    as_of_date=as_of_date,
                )
            except (TypeError, ValueError) as exc:
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.INVALID_FINANCIAL_VALUE,
                        severity=DiscrepancySeverity.ERROR,
                        message=str(exc),
                        line_number=line.line_number,
                        sku=line.sku,
                    )
                )
                continue

            delivery_assessments[po_key] = assessment

            if po_key not in emitted_delivery_state_keys:
                emitted_delivery_state_keys.add(po_key)
                if assessment.state == DeliveryState.DELIVERY_PENDING:
                    discrepancies.append(
                        Discrepancy(
                            code=DiscrepancyCode.DELIVERY_PENDING,
                            severity=DiscrepancySeverity.ERROR,
                            message=f"Delivery pending for SKU {line.sku}; cannot verify billed quantity against receipt",
                            line_number=line.line_number,
                            sku=line.sku,
                            expected=po_qty,
                            actual=assessment.net_delivered_quantity,
                            variance=assessment.net_delivered_quantity - po_qty,
                        )
                    )
                elif assessment.state == DeliveryState.PARTIAL_DELIVERY:
                    discrepancies.append(
                        Discrepancy(
                            code=DiscrepancyCode.PARTIAL_DELIVERY,
                            severity=DiscrepancySeverity.WARNING,
                            message=f"Partial delivery in progress for SKU {line.sku}",
                            line_number=line.line_number,
                            sku=line.sku,
                            expected=po_qty,
                            actual=assessment.net_delivered_quantity,
                            variance=assessment.net_delivered_quantity - po_qty,
                        )
                    )
                elif assessment.state == DeliveryState.CONFIRMED_DELIVERY_SHORTAGE:
                    discrepancies.append(
                        Discrepancy(
                            code=DiscrepancyCode.CONFIRMED_DELIVERY_SHORTAGE,
                            severity=DiscrepancySeverity.WARNING,
                            message=f"Confirmed delivery shortage for SKU {line.sku}",
                            line_number=line.line_number,
                            sku=line.sku,
                            expected=po_qty,
                            actual=assessment.net_delivered_quantity,
                            variance=assessment.net_delivered_quantity - po_qty,
                        )
                    )

            # Only compare billed qty against received qty when a receipt actually exists (not pending).
            if assessment.state != DeliveryState.DELIVERY_PENDING:
                net_delivered = assessment.net_delivered_quantity
                if new_cumulative_qty > net_delivered:
                    discrepancies.append(
                        Discrepancy(
                            code=DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED,
                            severity=DiscrepancySeverity.ERROR,
                            message=f"Invoiced quantity for SKU {line.sku} exceeds net undamaged delivered quantity",
                            line_number=line.line_number,
                            sku=line.sku,
                            expected=net_delivered,
                            actual=new_cumulative_qty,
                            variance=new_cumulative_qty - net_delivered,
                        )
                    )
                    # Track billed-but-undelivered exposure on within-PO units without double-counting price excess.
                    billed_within_po_cum = min(new_cumulative_qty, po_qty)
                    prior_billed_or_delivered = max(prev_qty, net_delivered)
                    incremental_undelivered = max(
                        Decimal("0.0000"),
                        round_storage(billed_within_po_cum - prior_billed_or_delivered),
                    )
                    base_unit_val = min(inv_price, po_price)
                    undelivered_billed_amount += round_currency(
                        incremental_undelivered * base_unit_val,
                        currency=inv_currency,
                    )

    # 5. Quantity underbilling check when the invoice is explicitly marked final.
    if invoice.is_final_invoice:
        for po_key, po_line in po_entries:
            po_qty = round_storage(to_decimal(po_line.ordered_quantity, field_name="ordered_quantity"))
            po_price = to_decimal(po_line.unit_price, field_name="po_unit_price")
            billed_qty = cumulative_invoiced.get(po_key)
            norm_po_sku = _norm_sku(po_line.sku)
            if billed_qty is None and len(po_by_sku[norm_po_sku]) == 1:
                billed_qty = cumulative_invoiced.get(
                    po_line.sku,
                    cumulative_invoiced.get(norm_po_sku, Decimal("0.0000")),
                )
            billed_qty = billed_qty if billed_qty is not None else Decimal("0.0000")

            if billed_qty < po_qty:
                short_billed_qty = round_storage(po_qty - billed_qty)
                under_amt = round_currency(short_billed_qty * po_price, currency=inv_currency)
                quantity_underbilling += under_amt
                discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.QUANTITY_UNDERBILLED,
                        severity=DiscrepancySeverity.WARNING,
                        message=f"Final invoice billed fewer units than ordered for SKU {po_line.sku}",
                        line_number=po_line.line_number,
                        sku=po_line.sku,
                        expected=po_qty,
                        actual=billed_qty,
                        variance=billed_qty - po_qty,
                    )
                )

    total_overbilling = round_currency(
        price_overbilling + quantity_overbilling + tax_overbilling,
        currency=inv_currency,
    )
    total_underbilling = round_currency(
        price_underbilling + quantity_underbilling + tax_underbilling,
        currency=inv_currency,
    )
    total_variance = round_currency(
        total_overbilling - total_underbilling,
        currency=inv_currency,
    )

    has_errors = any(d.severity == DiscrepancySeverity.ERROR for d in discrepancies)
    return ValidationReport(
        is_valid=not has_errors,
        discrepancies=tuple(discrepancies),
        total_overbilling=total_overbilling,
        total_variance=total_variance,
        price_overbilling=round_currency(price_overbilling, currency=inv_currency),
        quantity_overbilling=round_currency(quantity_overbilling, currency=inv_currency),
        tax_overbilling=round_currency(tax_overbilling, currency=inv_currency),
        price_underbilling=round_currency(price_underbilling, currency=inv_currency),
        quantity_underbilling=round_currency(quantity_underbilling, currency=inv_currency),
        tax_underbilling=round_currency(tax_underbilling, currency=inv_currency),
        total_underbilling=total_underbilling,
        undelivered_billed_amount=round_currency(undelivered_billed_amount, currency=inv_currency),
        delivery_assessments=delivery_assessments,
    )
