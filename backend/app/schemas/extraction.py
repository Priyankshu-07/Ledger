from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ledger.money import (
    calculate_document_totals,
    calculate_line_amounts,
    convert_currency,
    get_currency_decimals,
    normalize_currency_code,
    round_currency,
    round_storage,
    to_decimal,
)
from app.models.enums import DocumentType


class RowValidationError(BaseModel):
    model_config = ConfigDict(frozen=True)

    row_number: int | None = None
    field: str | None = None
    message: str


class ExtractedPOLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    line_number: int = Field(ge=1)
    sku: str | None = None
    description: str = Field(min_length=1)
    unit: str = "UNIT"
    ordered_quantity: Decimal
    unit_price: Decimal
    tax_rate: Decimal = Decimal("0")
    line_subtotal: Decimal
    tax_amount: Decimal
    line_total: Decimal
    po_line_number: int | None = None


class ExtractedPurchaseOrder(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_type: Literal[DocumentType.PURCHASE_ORDER] = DocumentType.PURCHASE_ORDER
    po_number: str = Field(min_length=1, max_length=128)
    order_date: date
    expected_delivery_date: date | None = None
    currency: str = "INR"
    base_currency: str = "INR"
    fx_rate: Decimal = Decimal("1.00000000")
    fx_rate_date: date | None = None
    fx_rate_source: str | None = None
    subtotal: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    base_subtotal: Decimal
    base_tax_amount: Decimal
    base_total_amount: Decimal
    notes: str | None = None
    items: list[ExtractedPOLine] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_fx_and_lines(self) -> ExtractedPurchaseOrder:
        if self.currency == self.base_currency and self.fx_rate != Decimal("1"):
            raise ValueError("fx_rate must equal 1 when currency matches base_currency")
        if self.fx_rate <= 0:
            raise ValueError("fx_rate must be positive")
        return self


class ExtractedInvoiceLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    line_number: int = Field(ge=1)
    sku: str | None = None
    description: str = Field(min_length=1)
    unit: str = "UNIT"
    invoiced_quantity: Decimal
    unit_price: Decimal
    tax_rate: Decimal = Decimal("0")
    line_subtotal: Decimal
    tax_amount: Decimal
    line_total: Decimal
    po_line_number: int | None = None


class ExtractedInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_type: Literal[DocumentType.INVOICE] = DocumentType.INVOICE
    invoice_number: str = Field(min_length=1, max_length=128)
    po_number_ref: str | None = None
    invoice_date: date
    due_date: date | None = None
    currency: str = "INR"
    base_currency: str = "INR"
    fx_rate: Decimal = Decimal("1.00000000")
    fx_rate_date: date | None = None
    fx_rate_source: str | None = None
    subtotal: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    base_subtotal: Decimal
    base_tax_amount: Decimal
    base_total_amount: Decimal
    is_final_invoice: bool = False
    items: list[ExtractedInvoiceLine] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_fx(self) -> ExtractedInvoice:
        if self.currency == self.base_currency and self.fx_rate != Decimal("1"):
            raise ValueError("fx_rate must equal 1 when currency matches base_currency")
        if self.fx_rate <= 0:
            raise ValueError("fx_rate must be positive")
        return self


class ExtractedDeliveryLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    line_number: int = Field(ge=1)
    sku: str | None = None
    description: str = Field(min_length=1)
    unit: str = "UNIT"
    received_quantity: Decimal
    damaged_quantity: Decimal = Decimal("0")
    po_line_number: int | None = None

    @model_validator(mode="after")
    def _check_quantities(self) -> ExtractedDeliveryLine:
        if self.received_quantity < 0 or self.damaged_quantity < 0:
            raise ValueError("received_quantity and damaged_quantity cannot be negative")
        if self.damaged_quantity > self.received_quantity:
            raise ValueError("damaged_quantity cannot exceed received_quantity")
        return self


class ExtractedDeliveryReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_type: Literal[DocumentType.DELIVERY_RECEIPT] = DocumentType.DELIVERY_RECEIPT
    delivery_number: str = Field(min_length=1, max_length=128)
    po_number_ref: str | None = None
    delivery_date: date
    notes: str | None = None
    items: list[ExtractedDeliveryLine] = Field(min_length=1)


ExtractedDocument = ExtractedPurchaseOrder | ExtractedInvoice | ExtractedDeliveryReceipt


def compute_base_snapshots(
    subtotal: Decimal,
    tax_amount: Decimal,
    total_amount: Decimal,
    *,
    currency: str,
    base_currency: str,
    fx_rate: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Compute immutable NUMERIC(18, 4) base-currency snapshot values."""
    curr = normalize_currency_code(currency)
    base_curr = normalize_currency_code(base_currency)
    get_currency_decimals(curr)
    get_currency_decimals(base_curr)

    if curr == base_curr:
        return (
            round_storage(subtotal),
            round_storage(tax_amount),
            round_storage(total_amount),
        )
    return (
        convert_currency(subtotal, fx_rate, target_currency=base_curr, precision="storage"),
        convert_currency(tax_amount, fx_rate, target_currency=base_curr, precision="storage"),
        convert_currency(total_amount, fx_rate, target_currency=base_curr, precision="storage"),
    )


__all__ = [
    "ExtractedDeliveryLine",
    "ExtractedDeliveryReceipt",
    "ExtractedDocument",
    "ExtractedInvoice",
    "ExtractedInvoiceLine",
    "ExtractedPOLine",
    "ExtractedPurchaseOrder",
    "RowValidationError",
    "calculate_document_totals",
    "calculate_line_amounts",
    "compute_base_snapshots",
    "round_currency",
    "round_storage",
    "to_decimal",
]
