from __future__ import annotations

from decimal import Decimal

import pytest

from app.ledger.balances import (
    calculate_invoice_net_payable,
    calculate_po_financial_balance,
    calculate_po_item_balance,
)
from app.ledger.duplicates import (
    VendorDocumentKey,
    find_duplicate_vendor_documents,
    is_duplicate_file_hash,
    is_duplicate_invoice,
)
from app.ledger.money import (
    LineAmounts,
    calculate_document_totals,
    calculate_line_amounts,
    calculate_line_subtotal,
    calculate_tax,
    convert_currency,
    round_currency,
    round_storage,
    to_decimal,
)
from app.ledger.rules import (
    DiscrepancyCode,
    InvoiceLineSpec,
    InvoiceSpec,
    POLineSpec,
    detect_short_deliveries,
    reconcile_invoice_against_po,
)
from app.ledger.state_machine import (
    InvalidStateTransitionError,
    can_transition,
    transition_status,
)
from app.models.enums import (
    DocumentProcessingStatus,
    InvoiceStatus,
    JobStatus,
    ReconciliationStatus,
)


def test_line_subtotal_tax_and_grand_total_calculation() -> None:
    line = calculate_line_amounts(
        quantity=Decimal("10"),
        unit_price=Decimal("1250.50"),
        tax_rate_percent=Decimal("18"),
        currency="INR",
    )
    assert line.line_subtotal == Decimal("12505.00")
    assert line.tax_amount == Decimal("2250.90")
    assert line.line_total == Decimal("14755.90")

    doc_totals = calculate_document_totals([line], currency="INR")
    assert doc_totals.subtotal == Decimal("12505.00")
    assert doc_totals.tax_amount == Decimal("2250.90")
    assert doc_totals.total_amount == Decimal("14755.90")


def test_decimal_precision_and_currency_rounding() -> None:
    # Classic binary float trap (0.1 + 0.2 != 0.3 in IEEE-754) stays exact in Decimal.
    total = to_decimal("0.1") + to_decimal("0.2")
    assert total == Decimal("0.3")

    assert round_currency(Decimal("100.125"), currency="INR") == Decimal("100.13")
    assert round_currency(Decimal("100.6"), currency="JPY") == Decimal("101")
    assert round_currency(Decimal("10.1235"), currency="KWD") == Decimal("10.124")
    assert round_storage(Decimal("50000.12345")) == Decimal("50000.1235")


def test_float_and_invalid_financial_values_rejected() -> None:
    with pytest.raises(TypeError, match="float"):
        to_decimal(50000.5)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="bool"):
        to_decimal(True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="finite"):
        to_decimal(Decimal("NaN"))

    with pytest.raises(ValueError, match="positive"):
        calculate_line_subtotal(Decimal("0"), Decimal("100"))

    with pytest.raises(ValueError, match="negative"):
        calculate_line_subtotal(Decimal("2"), Decimal("-10"))

    with pytest.raises(ValueError, match="between 0 and 100"):
        calculate_tax(Decimal("100"), Decimal("105"))


def test_zero_unit_price_and_zero_tax_allowed() -> None:
    line = calculate_line_amounts(
        quantity=Decimal("5"),
        unit_price=Decimal("0"),
        tax_rate_percent=Decimal("0"),
        currency="INR",
    )
    assert line == LineAmounts(
        line_subtotal=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        line_total=Decimal("0.00"),
    )


def test_currency_conversion_and_mismatch_detection() -> None:
    converted = convert_currency(Decimal("1000"), Decimal("83.50"), target_currency="INR")
    assert converted == Decimal("83500.00")

    with pytest.raises(ValueError, match="greater than zero"):
        convert_currency(Decimal("1000"), Decimal("0"), target_currency="INR")

    po_lines = [POLineSpec(sku="LAP-5440", unit_price=Decimal("600"), ordered_quantity=10)]
    invoice = InvoiceSpec(
        invoice_number="INV-USD-1",
        currency="USD",
        subtotal=Decimal("6000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("6000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="LAP-5440", unit_price=Decimal("600"), quantity=10)],
    )
    report = reconcile_invoice_against_po(invoice, po_lines, po_currency="INR")
    assert report.is_valid is False
    assert any(d.code == DiscrepancyCode.CURRENCY_MISMATCH for d in report.discrepancies)


def test_dell_laptop_overbilling_and_short_delivery_scenario() -> None:
    po_lines = [
        POLineSpec(
            sku="DELL-LAT-5440",
            unit_price=Decimal("50000.00"),
            ordered_quantity=Decimal("100"),
            tax_rate=Decimal("0"),
        )
    ]
    invoice = InvoiceSpec(
        invoice_number="INV-2027-001",
        currency="INR",
        subtotal=Decimal("5200000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("5200000.00"),
        lines=[
            InvoiceLineSpec(
                line_number=1,
                sku="DELL-LAT-5440",
                unit_price=Decimal("52000.00"),
                quantity=Decimal("100"),
                tax_rate=Decimal("0"),
                line_subtotal=Decimal("5200000.00"),
                tax_amount=Decimal("0.00"),
                line_total=Decimal("5200000.00"),
            )
        ],
    )

    report = reconcile_invoice_against_po(
        invoice,
        po_lines,
        po_currency="INR",
        delivered_by_sku={"DELL-LAT-5440": Decimal("90")},
    )

    assert report.is_valid is False
    assert report.total_overbilling == Decimal("200000.00")
    codes = {d.code for d in report.discrepancies}
    assert DiscrepancyCode.PRICE_EXCEEDS_PO in codes
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED in codes

    short_deliveries = detect_short_deliveries(po_lines, {"DELL-LAT-5440": Decimal("90")})
    assert len(short_deliveries) == 1
    assert short_deliveries[0].variance == Decimal("-10.0000")


def test_invoice_header_and_line_math_discrepancies() -> None:
    po_lines = [
        POLineSpec(
            sku="SKU-1",
            unit_price=Decimal("100.00"),
            ordered_quantity=Decimal("10"),
            tax_rate=Decimal("18"),
        )
    ]
    bad_invoice = InvoiceSpec(
        invoice_number="INV-BAD-MATH",
        currency="INR",
        subtotal=Decimal("1000.00"),
        tax_amount=Decimal("150.00"),  # Wrong tax (should be 180.00)
        total_amount=Decimal("1200.00"),  # Wrong total
        lines=[
            InvoiceLineSpec(
                line_number=1,
                sku="SKU-1",
                unit_price=Decimal("100.00"),
                quantity=Decimal("10"),
                tax_rate=Decimal("18"),
                line_subtotal=Decimal("1000.00"),
                tax_amount=Decimal("150.00"),
                line_total=Decimal("1200.00"),
            )
        ],
    )
    report = reconcile_invoice_against_po(bad_invoice, po_lines, po_currency="INR")
    codes = {d.code for d in report.discrepancies}
    assert report.is_valid is False
    assert DiscrepancyCode.TAX_CALCULATION_MISMATCH in codes
    assert DiscrepancyCode.LINE_CALCULATION_MISMATCH in codes
    assert DiscrepancyCode.HEADER_TAX_MISMATCH in codes
    assert DiscrepancyCode.HEADER_TOTAL_MISMATCH in codes


def test_partial_deliveries_and_split_invoices_balances() -> None:
    balance = calculate_po_item_balance(
        sku="DELL-LAT-5440",
        ordered_quantity=Decimal("100"),
        delivered_quantities=[Decimal("40"), Decimal("50")],
        damaged_quantities=[Decimal("2")],
        invoiced_quantities=[Decimal("40"), Decimal("35")],
        credited_quantities=[Decimal("5")],
    )
    assert balance.delivered_quantity == Decimal("90.0000")
    assert balance.net_delivered_quantity == Decimal("88.0000")
    assert balance.net_invoiced_quantity == Decimal("70.0000")
    assert balance.remaining_to_deliver == Decimal("12.0000")
    assert balance.remaining_to_invoice == Decimal("30.0000")
    assert balance.unbilled_delivered_quantity == Decimal("18.0000")
    assert balance.over_invoiced_quantity == Decimal("0.0000")

    fin_bal = calculate_po_financial_balance(
        po_total=Decimal("5000000"),
        invoiced_totals=[Decimal("2000000"), Decimal("1750000")],
        credit_note_totals=[Decimal("250000")],
        currency="INR",
    )
    assert fin_bal.net_invoiced_amount == Decimal("3500000.00")
    assert fin_bal.remaining_amount == Decimal("1500000.00")
    assert fin_bal.overbilled_amount == Decimal("0.00")

    assert calculate_invoice_net_payable(Decimal("2000000"), [Decimal("250000")]) == Decimal("1750000.00")


def test_split_invoices_within_po_limit_then_exceeding() -> None:
    po_lines = [POLineSpec(sku="MON-27", unit_price=Decimal("10000"), ordered_quantity=10)]
    delivered = {"MON-27": Decimal("10")}

    # First split invoice for 6 units succeeds cleanly.
    inv1 = InvoiceSpec(
        invoice_number="INV-SPLIT-1",
        currency="INR",
        subtotal=Decimal("60000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("60000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="MON-27", unit_price=Decimal("10000"), quantity=6)],
    )
    report1 = reconcile_invoice_against_po(inv1, po_lines, delivered_by_sku=delivered)
    assert report1.is_valid is True

    # Second split invoice for 5 units pushes cumulative qty to 11 > 10.
    inv2 = InvoiceSpec(
        invoice_number="INV-SPLIT-2",
        currency="INR",
        subtotal=Decimal("50000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("50000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="MON-27", unit_price=Decimal("10000"), quantity=5)],
    )
    report2 = reconcile_invoice_against_po(
        inv2,
        po_lines,
        delivered_by_sku=delivered,
        previously_invoiced_by_sku={"MON-27": Decimal("6")},
    )
    assert report2.is_valid is False
    assert report2.total_overbilling == Decimal("10000.00")
    codes = {d.code for d in report2.discrepancies}
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_PO in codes
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED in codes


def test_vendor_scoped_invoice_duplicates_and_file_hash_separation() -> None:
    existing = [
        VendorDocumentKey(vendor_id="vendor-a", document_number="INV-001"),
        VendorDocumentKey(vendor_id="vendor-b", document_number="INV-001"),
    ]
    # Vendor C issuing INV-001 is allowed.
    assert is_duplicate_invoice("vendor-c", "INV-001", existing) is False
    # Vendor A re-submitting inv-001 (even with extra whitespace) is flagged.
    assert is_duplicate_invoice("vendor-a", "  inv-001 ", existing) is True

    dups = find_duplicate_vendor_documents(
        [*existing, VendorDocumentKey(vendor_id="vendor-a", document_number="inv-001")]
    )
    assert dups == [("vendor-a", "INV-001")]

    sha = "a" * 64
    assert is_duplicate_file_hash(sha, {sha.upper()}) is True
    assert is_duplicate_file_hash("b" * 64, {sha}) is False


def test_state_machine_valid_and_invalid_transitions() -> None:
    assert can_transition(ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.APPROVED) is True
    assert (
        transition_status(ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.APPROVED)
        == ReconciliationStatus.APPROVED
    )

    with pytest.raises(InvalidStateTransitionError):
        transition_status(ReconciliationStatus.APPROVED, ReconciliationStatus.REJECTED)

    with pytest.raises(InvalidStateTransitionError):
        transition_status(ReconciliationStatus.REJECTED, ReconciliationStatus.APPROVED)

    with pytest.raises(InvalidStateTransitionError):
        transition_status(InvoiceStatus.APPROVED, InvoiceStatus.DRAFT)

    assert (
        transition_status(DocumentProcessingStatus.FAILED, DocumentProcessingStatus.QUEUED)
        == DocumentProcessingStatus.QUEUED
    )
    assert transition_status(JobStatus.RETRYING, JobStatus.PROCESSING) == JobStatus.PROCESSING
