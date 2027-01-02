from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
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
from app.models.enums import CreditNoteStatus
from app.models.mixins import (
    MONEY_PRECISION,
    QUANTITY_PRECISION,
    TAX_RATE_PRECISION,
    FXSnapshotMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

if TYPE_CHECKING:
    from app.models.document import Document
    from app.models.invoice import Invoice, InvoiceItem
    from app.models.vendor import Vendor


class CreditNote(UUIDPrimaryKeyMixin, TimestampMixin, FXSnapshotMixin, Base):
    __tablename__ = "credit_notes"
    __table_args__ = (
        UniqueConstraint(
            "vendor_id",
            "credit_note_number",
            name="uq_credit_notes_vendor_credit_note_number",
        ),
        Index(
            "uq_credit_notes_vendor_credit_note_number_norm",
            "vendor_id",
            text("upper(regexp_replace(btrim(credit_note_number), '\\s+', ' ', 'g'))"),
            unique=True,
        ),
        CheckConstraint(
            "char_length(trim(credit_note_number)) > 0",
            name="credit_note_number_not_blank",
        ),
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
        CheckConstraint("tax_adjustment >= 0", name="tax_adjustment_non_negative"),
        CheckConstraint("total_credit_amount >= 0", name="total_credit_amount_non_negative"),
        CheckConstraint("base_subtotal >= 0", name="base_subtotal_non_negative"),
        CheckConstraint("base_tax_adjustment >= 0", name="base_tax_adjustment_non_negative"),
        CheckConstraint(
            "base_total_credit_amount >= 0",
            name="base_total_credit_amount_non_negative",
        ),
    )

    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vendors.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    original_invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    credit_note_number: Mapped[str] = mapped_column(String(128), nullable=False)
    credit_note_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[CreditNoteStatus] = mapped_column(
        Enum(CreditNoteStatus, name="credit_note_status_enum"),
        nullable=False,
        default=CreditNoteStatus.ISSUED,
        index=True,
    )

    subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_adjustment: Mapped[Decimal] = mapped_column(
        MONEY_PRECISION, nullable=False, default=Decimal("0")
    )
    total_credit_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    base_subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    base_tax_adjustment: Mapped[Decimal] = mapped_column(
        MONEY_PRECISION, nullable=False, default=Decimal("0")
    )
    base_total_credit_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    vendor: Mapped[Vendor] = relationship(back_populates="credit_notes")
    original_invoice: Mapped[Invoice] = relationship(back_populates="credit_notes")
    document: Mapped[Document | None] = relationship()
    items: Mapped[list[CreditNoteItem]] = relationship(
        back_populates="credit_note",
        order_by="CreditNoteItem.line_number",
    )


class CreditNoteItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "credit_note_items"
    __table_args__ = (
        UniqueConstraint(
            "credit_note_id",
            "line_number",
            name="uq_credit_note_items_cn_line",
        ),
        CheckConstraint("line_number >= 1", name="line_number_positive"),
        CheckConstraint("adjusted_quantity >= 0", name="adjusted_quantity_non_negative"),
        CheckConstraint("unit_price_adjustment >= 0", name="unit_price_adjustment_non_negative"),
        CheckConstraint("tax_rate >= 0 AND tax_rate <= 100", name="tax_rate_range"),
        CheckConstraint("line_subtotal >= 0", name="line_subtotal_non_negative"),
        CheckConstraint("tax_adjustment >= 0", name="tax_adjustment_non_negative"),
        CheckConstraint("line_total >= 0", name="line_total_non_negative"),
    )

    credit_note_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("credit_notes.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    original_invoice_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoice_items.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sku: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    adjusted_quantity: Mapped[Decimal] = mapped_column(
        QUANTITY_PRECISION, nullable=False, default=Decimal("0")
    )
    unit_price_adjustment: Mapped[Decimal] = mapped_column(
        MONEY_PRECISION, nullable=False, default=Decimal("0")
    )
    tax_rate: Mapped[Decimal] = mapped_column(
        TAX_RATE_PRECISION, nullable=False, default=Decimal("0")
    )
    line_subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_adjustment: Mapped[Decimal] = mapped_column(
        MONEY_PRECISION, nullable=False, default=Decimal("0")
    )
    line_total: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    credit_note: Mapped[CreditNote] = relationship(back_populates="items")
    original_invoice_item: Mapped[InvoiceItem | None] = relationship()
