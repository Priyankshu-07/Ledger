from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.ledger.balances import (
    CreditAmountEntry,
    CreditQuantityEntry,
    DeliveryEntry,
    DuplicateBalanceEntryError,
    InvoiceAmountEntry,
    InvoiceQuantityEntry,
    OverCreditError,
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
    UnsupportedCurrencyError,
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
    DeliveryState,
    DeliveryStatusSpec,
    DiscrepancyCode,
    InvoiceLineSpec,
    InvoiceSpec,
    POLineSpec,
    classify_delivery_state,
    evaluate_deliveries,
    reconcile_invoice_against_po,
)
from app.ledger.state_machine import (
    InvalidStateTransitionError,
    can_transition,
    transition_status,
)
from app.models.enums import (
    CreditNoteStatus,
    DeliveryStatus,
    DocumentProcessingStatus,
    InvoiceStatus,
    JobStatus,
    MatchStatus,
    POFulfilmentStatus,
    POInvoicingStatus,
    PurchaseOrderStatus,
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


def test_intermediate_decimal_precision_and_line_amounts_invariant() -> None:
    # 1 * 10.005 rounds up to 10.01, so taxing the rounded subtotal gives 5.01,
    # whereas computing 50% tax on the unrounded 10.005 gives 5.0025 -> 5.00.
    line = calculate_line_amounts(
        quantity=Decimal("1"),
        unit_price=Decimal("10.005"),
        tax_rate_percent=Decimal("50"),
        currency="INR",
    )
    assert line.line_subtotal == Decimal("10.01")
    assert line.tax_amount == Decimal("5.00")
    assert line.line_total == Decimal("15.01")
    assert line.line_subtotal + line.tax_amount == line.line_total

    # Inconsistent LineAmounts must be rejected at construction.
    with pytest.raises(ValueError, match="Inconsistent LineAmounts"):
        LineAmounts(
            line_subtotal=Decimal("100.00"),
            tax_amount=Decimal("18.00"),
            line_total=Decimal("120.00"),
        )


def test_decimal_precision_and_currency_rounding() -> None:
    total = to_decimal("0.1") + to_decimal("0.2")
    assert total == Decimal("0.3")

    assert round_currency(Decimal("100.125"), currency="INR") == Decimal("100.13")
    assert round_currency(Decimal("100.6"), currency="JPY") == Decimal("101")
    assert round_currency(Decimal("100.6"), currency="VND") == Decimal("101")
    assert round_currency(Decimal("10.1235"), currency="KWD") == Decimal("10.124")
    assert round_currency(Decimal("10.1235"), currency="BHD") == Decimal("10.124")
    assert round_storage(Decimal("50000.12345")) == Decimal("50000.1235")


def test_unsupported_currency_rejected_unless_explicit_fallback() -> None:
    with pytest.raises(UnsupportedCurrencyError, match="XYZ"):
        round_currency(Decimal("10.555"), currency="XYZ")

    assert round_currency(Decimal("10.555"), currency="XYZ", fallback_decimals=2) == Decimal("10.56")

    with pytest.raises(ValueError, match="Invalid ISO currency code"):
        round_currency(Decimal("10"), currency="US1")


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


def test_currency_conversion_precision_and_guards() -> None:
    converted = convert_currency(Decimal("1000"), Decimal("83.50"), target_currency="INR")
    assert converted == Decimal("83500.00")

    snapshot = convert_currency(
        Decimal("1000.1234"),
        Decimal("83.45678912"),
        target_currency="INR",
        precision="storage",
    )
    assert snapshot == Decimal("83467.0877")

    with pytest.raises(ValueError, match="negative"):
        convert_currency(Decimal("-100"), Decimal("83.50"), target_currency="INR")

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


def test_delivery_states_pending_partial_and_confirmed_shortage() -> None:
    # Missing delivery info -> DELIVERY_PENDING, never a confirmed shortage.
    pending_missing = classify_delivery_state("LAP-1", Decimal("100"), None)
    assert pending_missing.state == DeliveryState.DELIVERY_PENDING
    assert pending_missing.shortage_quantity == Decimal("0.0000")
    assert pending_missing.pending_quantity == Decimal("100.0000")

    # Zero received while still open -> DELIVERY_PENDING.
    pending_zero = classify_delivery_state(
        "LAP-1",
        Decimal("100"),
        DeliveryStatusSpec(sku="LAP-1", received_quantity=Decimal("0"), has_delivery_receipt=False),
    )
    assert pending_zero.state == DeliveryState.DELIVERY_PENDING

    # Open partial delivery (40 received, 2 damaged -> 38 net) -> PARTIAL_DELIVERY.
    partial = classify_delivery_state(
        "LAP-1",
        Decimal("100"),
        DeliveryStatusSpec(
            sku="LAP-1",
            received_quantity=Decimal("40"),
            damaged_quantity=Decimal("2"),
            is_final_delivery=False,
            expected_delivery_date=date(2027, 1, 15),
        ),
        as_of_date=date(2027, 1, 5),
    )
    assert partial.state == DeliveryState.PARTIAL_DELIVERY
    assert partial.net_delivered_quantity == Decimal("38.0000")
    assert partial.pending_quantity == Decimal("62.0000")
    assert partial.shortage_quantity == Decimal("0.0000")

    # Marked final with 90 of 100 -> CONFIRMED_DELIVERY_SHORTAGE.
    shortage_final = classify_delivery_state(
        "LAP-1",
        Decimal("100"),
        DeliveryStatusSpec(
            sku="LAP-1",
            received_quantity=Decimal("90"),
            is_final_delivery=True,
        ),
    )
    assert shortage_final.state == DeliveryState.CONFIRMED_DELIVERY_SHORTAGE
    assert shortage_final.shortage_quantity == Decimal("10.0000")

    # Past expected delivery date with partial receipt -> CONFIRMED_DELIVERY_SHORTAGE.
    shortage_overdue = classify_delivery_state(
        "LAP-1",
        Decimal("100"),
        DeliveryStatusSpec(
            sku="LAP-1",
            received_quantity=Decimal("90"),
            is_final_delivery=False,
            expected_delivery_date=date(2027, 1, 10),
        ),
        as_of_date=date(2027, 1, 12),
    )
    assert shortage_overdue.state == DeliveryState.CONFIRMED_DELIVERY_SHORTAGE
    assert shortage_overdue.is_overdue is True


def test_invoice_with_pending_delivery_is_not_classified_as_confirmed_shortage() -> None:
    po_lines = [POLineSpec(sku="DELL-LAT-5440", unit_price=Decimal("50000"), ordered_quantity=10)]
    invoice = InvoiceSpec(
        invoice_number="INV-EARLY",
        currency="INR",
        subtotal=Decimal("500000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("500000.00"),
        lines=[
            InvoiceLineSpec(line_number=1, sku="DELL-LAT-5440", unit_price=Decimal("50000"), quantity=10)
        ],
    )
    # Empty deliveries mapping -> no receipt yet.
    report = reconcile_invoice_against_po(invoice, po_lines, deliveries={})
    codes = {d.code for d in report.discrepancies}
    assert report.is_valid is False
    assert DiscrepancyCode.DELIVERY_PENDING in codes
    assert DiscrepancyCode.CONFIRMED_DELIVERY_SHORTAGE not in codes
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED not in codes


def test_dell_laptop_overbilling_and_confirmed_shortage_scenario() -> None:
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
    delivery = DeliveryStatusSpec(
        sku="DELL-LAT-5440",
        received_quantity=Decimal("90"),
        is_final_delivery=True,
    )

    report = reconcile_invoice_against_po(
        invoice,
        po_lines,
        po_currency="INR",
        deliveries={"DELL-LAT-5440": delivery},
    )

    assert report.is_valid is False
    assert report.price_overbilling == Decimal("200000.00")
    assert report.total_overbilling == Decimal("200000.00")
    # 10 undelivered laptops valued at PO unit price (no double-counting the Rs 2,000 price excess).
    assert report.undelivered_billed_amount == Decimal("500000.00")
    codes = {d.code for d in report.discrepancies}
    assert DiscrepancyCode.PRICE_EXCEEDS_PO in codes
    assert DiscrepancyCode.CONFIRMED_DELIVERY_SHORTAGE in codes
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED in codes

    delivery_issues = evaluate_deliveries(po_lines, {"DELL-LAT-5440": delivery})
    assert len(delivery_issues) == 1
    assert delivery_issues[0].code == DiscrepancyCode.CONFIRMED_DELIVERY_SHORTAGE
    assert delivery_issues[0].variance == Decimal("-10.0000")


def test_tax_overbilling_and_mixed_price_qty_underbilling_separation() -> None:
    # Line 1: cheaper unit price (80 vs PO 100) + excess qty (12 vs PO 10)
    # Line 2: exact price & qty, but overcharged tax rate (28% vs PO 18%)
    po_lines = [
        POLineSpec(sku="ITEM-A", unit_price=Decimal("100"), ordered_quantity=10, tax_rate=Decimal("0")),
        POLineSpec(sku="ITEM-B", unit_price=Decimal("1000"), ordered_quantity=10, tax_rate=Decimal("18")),
    ]
    invoice = InvoiceSpec(
        invoice_number="INV-MIXED",
        currency="INR",
        subtotal=Decimal("10960.00"),
        tax_amount=Decimal("2800.00"),
        total_amount=Decimal("13760.00"),
        lines=[
            InvoiceLineSpec(line_number=1, sku="ITEM-A", unit_price=Decimal("80"), quantity=12, tax_rate=Decimal("0")),
            InvoiceLineSpec(line_number=2, sku="ITEM-B", unit_price=Decimal("1000"), quantity=10, tax_rate=Decimal("28")),
        ],
    )
    report = reconcile_invoice_against_po(invoice, po_lines)

    assert report.is_valid is False
    # ITEM-A: 10 authorized units @ -20 = 200 price underbilling; 2 excess units @ actual 80 = 160 qty overbilling.
    assert report.price_underbilling == Decimal("200.00")
    assert report.quantity_overbilling == Decimal("160.00")
    # ITEM-B: 28% tax (2800) vs 18% PO tax (1800) = 1000 tax overbilling.
    assert report.tax_overbilling == Decimal("1000.00")
    # Gross totals stay separate (no silent netting between lines).
    assert report.total_overbilling == Decimal("1160.00")
    assert report.total_underbilling == Decimal("200.00")
    assert report.total_variance == Decimal("960.00")


def test_final_invoice_quantity_underbilling_vs_split_invoice() -> None:
    po_lines = [POLineSpec(sku="MON-27", unit_price=Decimal("10000"), ordered_quantity=10)]
    partial_delivery = {"MON-27": DeliveryStatusSpec(sku="MON-27", received_quantity=Decimal("6"))}

    # Split invoice for 6 units against 6 partially delivered units is valid!
    split_inv = InvoiceSpec(
        invoice_number="INV-SPLIT-1",
        currency="INR",
        subtotal=Decimal("60000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("60000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="MON-27", unit_price=Decimal("10000"), quantity=6)],
        is_final_invoice=False,
    )
    split_report = reconcile_invoice_against_po(split_inv, po_lines, deliveries=partial_delivery)
    assert split_report.is_valid is True
    assert split_report.quantity_underbilling == Decimal("0.00")
    assert any(d.code == DiscrepancyCode.PARTIAL_DELIVERY for d in split_report.discrepancies)

    # Final invoice for 6 units surfaces explicit quantity underbilling for 4 units.
    final_inv = InvoiceSpec(
        invoice_number="INV-FINAL-1",
        currency="INR",
        subtotal=Decimal("60000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("60000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="MON-27", unit_price=Decimal("10000"), quantity=6)],
        is_final_invoice=True,
    )
    final_report = reconcile_invoice_against_po(final_inv, po_lines, deliveries=partial_delivery)
    assert final_report.quantity_underbilling == Decimal("40000.00")
    assert final_report.total_underbilling == Decimal("40000.00")
    assert any(d.code == DiscrepancyCode.QUANTITY_UNDERBILLED for d in final_report.discrepancies)


def test_duplicate_sku_on_po_reports_ambiguity_and_supports_line_id_matching() -> None:
    po_lines = [
        POLineSpec(sku="CABLE-USB", unit_price=Decimal("500"), ordered_quantity=10, line_number=1, po_line_id="po-l1"),
        POLineSpec(sku="CABLE-USB", unit_price=Decimal("550"), ordered_quantity=20, line_number=2, po_line_id="po-l2"),
    ]

    # Without po_line_id / po_line_number, duplicate SKU must report ambiguity.
    ambiguous_inv = InvoiceSpec(
        invoice_number="INV-AMB",
        currency="INR",
        subtotal=Decimal("5000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("5000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="CABLE-USB", unit_price=Decimal("500"), quantity=10)],
    )
    amb_report = reconcile_invoice_against_po(ambiguous_inv, po_lines)
    assert amb_report.is_valid is False
    assert any(d.code == DiscrepancyCode.AMBIGUOUS_PO_LINE_MATCH for d in amb_report.discrepancies)

    # With explicit po_line_id, each duplicate-SKU line resolves unambiguously.
    clear_inv = InvoiceSpec(
        invoice_number="INV-CLEAR",
        currency="INR",
        subtotal=Decimal("16000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("16000.00"),
        lines=[
            InvoiceLineSpec(line_number=1, sku="CABLE-USB", unit_price=Decimal("500"), quantity=10, po_line_id="po-l1"),
            InvoiceLineSpec(line_number=2, sku="CABLE-USB", unit_price=Decimal("550"), quantity=20, po_line_id="po-l2"),
        ],
    )
    clear_report = reconcile_invoice_against_po(clear_inv, po_lines)
    assert clear_report.is_valid is True


def test_empty_invoice_and_malformed_values_return_structured_errors() -> None:
    po_lines = [POLineSpec(sku="SKU-1", unit_price=Decimal("100"), ordered_quantity=10)]

    empty_inv = InvoiceSpec(
        invoice_number="INV-EMPTY",
        currency="INR",
        subtotal=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("0.00"),
        lines=[],
    )
    empty_report = reconcile_invoice_against_po(empty_inv, po_lines)
    assert empty_report.is_valid is False
    assert any(d.code == DiscrepancyCode.EMPTY_INVOICE for d in empty_report.discrepancies)

    # Malformed line_subtotal / float header must NOT crash validation.
    malformed_inv = InvoiceSpec(
        invoice_number="INV-BAD",
        currency="INR",
        subtotal="not-a-number",
        tax_amount=Decimal("0"),
        total_amount=Decimal("100"),
        lines=[
            InvoiceLineSpec(
                line_number=1,
                sku="SKU-1",
                unit_price=Decimal("100"),
                quantity=Decimal("1"),
                line_subtotal="corrupt",
            )
        ],
    )
    malformed_report = reconcile_invoice_against_po(malformed_inv, po_lines)
    assert malformed_report.is_valid is False
    assert any(d.code == DiscrepancyCode.INVALID_FINANCIAL_VALUE for d in malformed_report.discrepancies)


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
        tax_amount=Decimal("150.00"),
        total_amount=Decimal("1200.00"),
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


def test_partial_deliveries_split_invoices_and_status_filtering_balances() -> None:
    balance = calculate_po_item_balance(
        sku="DELL-LAT-5440",
        ordered_quantity=Decimal("100"),
        deliveries=[
            DeliveryEntry(document_id="dr-1", received_quantity=Decimal("40"), damaged_quantity=Decimal("2")),
            DeliveryEntry(document_id="dr-2", received_quantity=Decimal("50")),
            DeliveryEntry(
                document_id="dr-cancelled",
                received_quantity=Decimal("99"),
                status=DeliveryStatus.CANCELLED,
            ),
        ],
        invoices=[
            InvoiceQuantityEntry(document_id="inv-1", quantity=Decimal("40")),
            InvoiceQuantityEntry(document_id="inv-2", quantity=Decimal("35")),
            InvoiceQuantityEntry(document_id="inv-rejected", quantity=Decimal("50"), status=InvoiceStatus.REJECTED),
            InvoiceQuantityEntry(document_id="inv-cancelled", quantity=Decimal("25"), status=InvoiceStatus.CANCELLED),
        ],
        credits=[
            CreditQuantityEntry(document_id="cn-1", quantity=Decimal("5")),
            CreditQuantityEntry(document_id="cn-cancelled", quantity=Decimal("10"), status=CreditNoteStatus.CANCELLED),
        ],
    )
    assert balance.delivered_quantity == Decimal("90.0000")
    assert balance.damaged_quantity == Decimal("2.0000")
    assert balance.net_delivered_quantity == Decimal("88.0000")
    assert balance.net_invoiced_quantity == Decimal("70.0000")
    assert balance.remaining_to_deliver == Decimal("12.0000")
    assert balance.remaining_to_invoice == Decimal("30.0000")
    assert balance.unbilled_delivered_quantity == Decimal("18.0000")
    assert balance.over_invoiced_quantity == Decimal("0.0000")

    fin_bal = calculate_po_financial_balance(
        po_total=Decimal("5000000"),
        invoices=[
            InvoiceAmountEntry(document_id="inv-1", amount=Decimal("2000000")),
            InvoiceAmountEntry(document_id="inv-2", amount=Decimal("1750000")),
            InvoiceAmountEntry(document_id="inv-void", amount=Decimal("999999"), status=InvoiceStatus.CANCELLED),
        ],
        credit_notes=[
            CreditAmountEntry(document_id="cn-1", amount=Decimal("250000")),
        ],
        currency="INR",
    )
    assert fin_bal.net_invoiced_amount == Decimal("3500000.00")
    assert fin_bal.remaining_amount == Decimal("1500000.00")
    assert fin_bal.overbilled_amount == Decimal("0.00")

    net_payable = calculate_invoice_net_payable(
        Decimal("2000000"),
        [CreditAmountEntry(document_id="cn-1", amount=Decimal("250000"))],
    )
    assert net_payable == Decimal("1750000.00")


def test_balance_guards_against_over_credit_duplicates_and_excess_damage() -> None:
    # Over-crediting quantity must fail instead of inflating remaining_to_invoice above ordered.
    with pytest.raises(OverCreditError):
        calculate_po_item_balance(
            sku="LAP-1",
            ordered_quantity=Decimal("100"),
            invoices=[InvoiceQuantityEntry(document_id="inv-1", quantity=Decimal("10"))],
            credits=[CreditQuantityEntry(document_id="cn-1", quantity=Decimal("15"))],
        )

    # Over-crediting monetary totals must fail.
    with pytest.raises(OverCreditError):
        calculate_po_financial_balance(
            po_total=Decimal("1000"),
            invoices=[InvoiceAmountEntry(document_id="inv-1", amount=Decimal("500"))],
            credit_notes=[CreditAmountEntry(document_id="cn-1", amount=Decimal("600"))],
        )

    with pytest.raises(OverCreditError):
        calculate_invoice_net_payable(
            Decimal("500"),
            [CreditAmountEntry(document_id="cn-1", amount=Decimal("501"))],
        )

    # Duplicate delivery or invoice IDs must be rejected.
    with pytest.raises(DuplicateBalanceEntryError, match="dr-1"):
        calculate_po_item_balance(
            sku="LAP-1",
            ordered_quantity=Decimal("100"),
            deliveries=[
                DeliveryEntry(document_id="dr-1", received_quantity=Decimal("10")),
                DeliveryEntry(document_id="dr-1", received_quantity=Decimal("10")),
            ],
        )

    with pytest.raises(DuplicateBalanceEntryError, match="inv-1"):
        calculate_po_item_balance(
            sku="LAP-1",
            ordered_quantity=Decimal("100"),
            invoices=[
                InvoiceQuantityEntry(document_id="inv-1", quantity=Decimal("10")),
                InvoiceQuantityEntry(document_id="inv-1", quantity=Decimal("10")),
            ],
        )

    # Damaged quantity exceeding received quantity on a delivery must be rejected.
    with pytest.raises(ValueError, match="damaged_quantity"):
        calculate_po_item_balance(
            sku="LAP-1",
            ordered_quantity=Decimal("100"),
            deliveries=[
                DeliveryEntry(document_id="dr-1", received_quantity=Decimal("10"), damaged_quantity=Decimal("12"))
            ],
        )


def test_split_invoices_within_po_limit_then_exceeding() -> None:
    po_lines = [POLineSpec(sku="MON-27", unit_price=Decimal("10000"), ordered_quantity=10)]
    delivered = {"MON-27": DeliveryStatusSpec(sku="MON-27", received_quantity=Decimal("10"))}

    inv1 = InvoiceSpec(
        invoice_number="INV-SPLIT-1",
        currency="INR",
        subtotal=Decimal("60000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("60000.00"),
        lines=[InvoiceLineSpec(line_number=1, sku="MON-27", unit_price=Decimal("10000"), quantity=6)],
    )
    report1 = reconcile_invoice_against_po(inv1, po_lines, deliveries=delivered)
    assert report1.is_valid is True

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
        deliveries=delivered,
        previously_invoiced_by_line={"MON-27": Decimal("6")},
    )
    assert report2.is_valid is False
    assert report2.quantity_overbilling == Decimal("10000.00")
    assert report2.total_overbilling == Decimal("10000.00")
    codes = {d.code for d in report2.discrepancies}
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_PO in codes
    assert DiscrepancyCode.INVOICED_QTY_EXCEEDS_DELIVERED in codes


def test_vendor_scoped_invoice_duplicates_and_file_hash_separation() -> None:
    existing = [
        VendorDocumentKey(vendor_id="vendor-a", document_number="INV-001"),
        VendorDocumentKey(vendor_id="vendor-b", document_number="INV-001"),
    ]
    assert is_duplicate_invoice("vendor-c", "INV-001", existing) is False
    assert is_duplicate_invoice("vendor-a", "  inv-001 ", existing) is True

    dups = find_duplicate_vendor_documents(
        [*existing, VendorDocumentKey(vendor_id="vendor-a", document_number="inv-001")]
    )
    assert dups == [("vendor-a", "INV-001")]

    sha = "a" * 64
    assert is_duplicate_file_hash(sha, {sha.upper()}) is True
    assert is_duplicate_file_hash("b" * 64, {sha}) is False
    with pytest.raises(ValueError, match="hexadecimal"):
        is_duplicate_file_hash("z" * 64, {sha})


def test_state_machine_all_entities_and_workflows() -> None:
    # DeliveryStatus transitions
    assert transition_status(DeliveryStatus.RECORDED, DeliveryStatus.VERIFIED) == DeliveryStatus.VERIFIED
    assert transition_status(DeliveryStatus.VERIFIED, DeliveryStatus.DISPUTED) == DeliveryStatus.DISPUTED
    assert transition_status(DeliveryStatus.DISPUTED, DeliveryStatus.VERIFIED) == DeliveryStatus.VERIFIED
    assert transition_status(DeliveryStatus.RECORDED, DeliveryStatus.CANCELLED) == DeliveryStatus.CANCELLED
    with pytest.raises(InvalidStateTransitionError):
        transition_status(DeliveryStatus.CANCELLED, DeliveryStatus.VERIFIED)

    # Separate PO fulfilment & invoicing tracks (repeated partial updates + independent progress)
    assert (
        transition_status(POFulfilmentStatus.NOT_DELIVERED, POFulfilmentStatus.PARTIALLY_DELIVERED)
        == POFulfilmentStatus.PARTIALLY_DELIVERED
    )
    assert (
        transition_status(POFulfilmentStatus.PARTIALLY_DELIVERED, POFulfilmentStatus.PARTIALLY_DELIVERED)
        == POFulfilmentStatus.PARTIALLY_DELIVERED
    )
    assert (
        transition_status(POFulfilmentStatus.PARTIALLY_DELIVERED, POFulfilmentStatus.FULLY_DELIVERED)
        == POFulfilmentStatus.FULLY_DELIVERED
    )
    with pytest.raises(InvalidStateTransitionError):
        transition_status(POFulfilmentStatus.FULLY_DELIVERED, POFulfilmentStatus.PARTIALLY_DELIVERED)

    assert (
        transition_status(POInvoicingStatus.NOT_INVOICED, POInvoicingStatus.PARTIALLY_INVOICED)
        == POInvoicingStatus.PARTIALLY_INVOICED
    )
    assert (
        transition_status(POInvoicingStatus.PARTIALLY_INVOICED, POInvoicingStatus.PARTIALLY_INVOICED)
        == POInvoicingStatus.PARTIALLY_INVOICED
    )
    assert (
        transition_status(POInvoicingStatus.PARTIALLY_INVOICED, POInvoicingStatus.FULLY_INVOICED)
        == POInvoicingStatus.FULLY_INVOICED
    )

    # Overall PO status supports invoice-before-delivery, repeated partial updates,
    # and reverting PARTIALLY_INVOICED -> ISSUED if its only invoice is rejected.
    assert (
        transition_status(PurchaseOrderStatus.PARTIALLY_INVOICED, PurchaseOrderStatus.PARTIALLY_DELIVERED)
        == PurchaseOrderStatus.PARTIALLY_DELIVERED
    )
    assert (
        transition_status(PurchaseOrderStatus.PARTIALLY_INVOICED, PurchaseOrderStatus.PARTIALLY_INVOICED)
        == PurchaseOrderStatus.PARTIALLY_INVOICED
    )
    assert (
        transition_status(PurchaseOrderStatus.PARTIALLY_INVOICED, PurchaseOrderStatus.ISSUED)
        == PurchaseOrderStatus.ISSUED
    )

    # Invoice cannot bypass verification to approve directly, but can recover from discrepancy.
    with pytest.raises(InvalidStateTransitionError):
        transition_status(InvoiceStatus.PENDING_VERIFICATION, InvoiceStatus.APPROVED)
    assert (
        transition_status(InvoiceStatus.DISCREPANCY_DETECTED, InvoiceStatus.MATCHED)
        == InvoiceStatus.MATCHED
    )
    assert (
        transition_status(InvoiceStatus.DISCREPANCY_DETECTED, InvoiceStatus.CANCELLED)
        == InvoiceStatus.CANCELLED
    )
    with pytest.raises(InvalidStateTransitionError):
        transition_status(InvoiceStatus.APPROVED, InvoiceStatus.DRAFT)

    # Reconciliation forward flow: MATCHED/DISCREPANCY_FOUND -> PENDING_REVIEW -> APPROVED/REJECTED,
    # or direct human decision from MATCHED/DISCREPANCY_FOUND -> APPROVED/REJECTED.
    assert (
        transition_status(ReconciliationStatus.MATCHED, ReconciliationStatus.PENDING_REVIEW)
        == ReconciliationStatus.PENDING_REVIEW
    )
    assert (
        transition_status(ReconciliationStatus.MATCHED, ReconciliationStatus.APPROVED)
        == ReconciliationStatus.APPROVED
    )
    assert (
        transition_status(ReconciliationStatus.DISCREPANCY_FOUND, ReconciliationStatus.REJECTED)
        == ReconciliationStatus.REJECTED
    )
    assert can_transition(ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.APPROVED) is True
    with pytest.raises(InvalidStateTransitionError):
        transition_status(ReconciliationStatus.PENDING_REVIEW, ReconciliationStatus.MATCHED)
    with pytest.raises(InvalidStateTransitionError):
        transition_status(ReconciliationStatus.APPROVED, ReconciliationStatus.REJECTED)
    with pytest.raises(InvalidStateTransitionError):
        transition_status(ReconciliationStatus.REJECTED, ReconciliationStatus.APPROVED)

    # POInvoicingStatus supports downward recalculation when a MATCHED invoice is rejected.
    assert (
        transition_status(POInvoicingStatus.FULLY_INVOICED, POInvoicingStatus.NOT_INVOICED)
        == POInvoicingStatus.NOT_INVOICED
    )

    # Match can be corrected from CONFIRMED -> REJECTED prior to financial approval; REJECTED is terminal.
    assert transition_status(MatchStatus.CONFIRMED, MatchStatus.REJECTED) == MatchStatus.REJECTED
    with pytest.raises(InvalidStateTransitionError):
        transition_status(MatchStatus.REJECTED, MatchStatus.CONFIRMED)

    assert (
        transition_status(DocumentProcessingStatus.FAILED, DocumentProcessingStatus.QUEUED)
        == DocumentProcessingStatus.QUEUED
    )
    assert transition_status(JobStatus.RETRYING, JobStatus.PROCESSING) == JobStatus.PROCESSING
