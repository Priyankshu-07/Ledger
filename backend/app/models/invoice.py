from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.enums import InvoiceStatus
from app.models.mixins import (
    MONEY_PRECISION,
    QUANTITY_PRECISION,
    TAX_RATE_PRECISION,
    FXSnapshotMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

if TYPE_CHECKING:
    from app.models.credit_note import CreditNote
    from app.models.document import Document
    from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
    from app.models.reconciliation import Reconciliation
    from app.models.vendor import Vendor


class Invoice(UUIDPrimaryKeyMixin, TimestampMixin, FXSnapshotMixin, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        # Business-level uniqueness is vendor-scoped, separate from raw file SHA-256 hashes.
        UniqueConstraint("vendor_id", "invoice_number", name="uq_invoices_vendor_invoice_number"),
        Index(
            "uq_invoices_vendor_invoice_number_norm",
            "vendor_id",
            text("upper(regexp_replace(btrim(invoice_number), '\\s+', ' ', 'g'))"),
            unique=True,
        ),
        CheckConstraint("char_length(trim(invoice_number)) > 0", name="invoice_number_not_blank"),
        CheckConstraint("fx_rate > 0", name="fx_rate_positive"),
        CheckConstraint(
            "currency <> base_currency OR fx_rate = 1",
            name="fx_rate_unity_same_currency",
        ),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso",
        ),
        CheckConstraint(
            "char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="base_currency_iso",
        ),
        CheckConstraint("subtotal >= 0", name="subtotal_non_negative"),
        CheckConstraint("tax_amount >= 0", name="tax_amount_non_negative"),
        CheckConstraint("total_amount >= 0", name="total_amount_non_negative"),
        CheckConstraint("base_subtotal >= 0", name="base_subtotal_non_negative"),
        CheckConstraint("base_tax_amount >= 0", name="base_tax_amount_non_negative"),
        CheckConstraint("base_total_amount >= 0", name="base_total_amount_non_negative"),
    )

    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vendors.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    purchase_order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_orders.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    invoice_number: Mapped[str] = mapped_column(String(128), nullable=False)
    po_number_ref: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    invoice_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_final_invoice: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(InvoiceStatus, name="invoice_status_enum"),
        nullable=False,
        default=InvoiceStatus.PENDING_VERIFICATION,
        index=True,
    )

    subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False, default=Decimal("0"))
    total_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    base_subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    base_tax_amount: Mapped[Decimal] = mapped_column(
        MONEY_PRECISION, nullable=False, default=Decimal("0")
    )
    base_total_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    vendor: Mapped[Vendor] = relationship(back_populates="invoices")
    purchase_order: Mapped[PurchaseOrder | None] = relationship(back_populates="invoices")
    document: Mapped[Document | None] = relationship()
    items: Mapped[list[InvoiceItem]] = relationship(
        back_populates="invoice",
        order_by="InvoiceItem.line_number",
    )
    credit_notes: Mapped[list[CreditNote]] = relationship(back_populates="original_invoice")
    reconciliations: Mapped[list[Reconciliation]] = relationship(back_populates="invoice")


class InvoiceItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "invoice_items"
    __table_args__ = (
        UniqueConstraint("invoice_id", "line_number", name="uq_invoice_items_invoice_line"),
        CheckConstraint("line_number >= 1", name="line_number_positive"),
        CheckConstraint("invoiced_quantity > 0", name="invoiced_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
        CheckConstraint("tax_rate >= 0 AND tax_rate <= 100", name="tax_rate_range"),
        CheckConstraint("line_subtotal >= 0", name="line_subtotal_non_negative"),
        CheckConstraint("tax_amount >= 0", name="tax_amount_non_negative"),
        CheckConstraint("line_total >= 0", name="line_total_non_negative"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    purchase_order_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_order_items.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sku: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="UNIT")
    invoiced_quantity: Mapped[Decimal] = mapped_column(QUANTITY_PRECISION, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(
        TAX_RATE_PRECISION, nullable=False, default=Decimal("0")
    )
    line_subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False, default=Decimal("0"))
    line_total: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    invoice: Mapped[Invoice] = relationship(back_populates="items")
    purchase_order_item: Mapped[PurchaseOrderItem | None] = relationship()
