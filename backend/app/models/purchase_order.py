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
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.enums import PurchaseOrderStatus
from app.models.mixins import (
    MONEY_PRECISION,
    QUANTITY_PRECISION,
    TAX_RATE_PRECISION,
    FXSnapshotMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

if TYPE_CHECKING:
    from app.models.delivery import DeliveryReceipt
    from app.models.document import Document
    from app.models.invoice import Invoice
    from app.models.reconciliation import Reconciliation
    from app.models.vendor import Vendor


class PurchaseOrder(UUIDPrimaryKeyMixin, TimestampMixin, FXSnapshotMixin, Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (
        UniqueConstraint("vendor_id", "po_number", name="uq_purchase_orders_vendor_po_number"),
        CheckConstraint("char_length(trim(po_number)) > 0", name="po_number_not_blank"),
        CheckConstraint("fx_rate > 0", name="fx_rate_positive"),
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
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    po_number: Mapped[str] = mapped_column(String(128), nullable=False)
    order_date: Mapped[date] = mapped_column(Date, nullable=False)
    expected_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[PurchaseOrderStatus] = mapped_column(
        Enum(PurchaseOrderStatus, name="purchase_order_status_enum"),
        nullable=False,
        default=PurchaseOrderStatus.ISSUED,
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

    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    vendor: Mapped[Vendor] = relationship(back_populates="purchase_orders")
    document: Mapped[Document | None] = relationship()
    items: Mapped[list[PurchaseOrderItem]] = relationship(
        back_populates="purchase_order",
        order_by="PurchaseOrderItem.line_number",
    )
    invoices: Mapped[list[Invoice]] = relationship(back_populates="purchase_order")
    delivery_receipts: Mapped[list[DeliveryReceipt]] = relationship(back_populates="purchase_order")
    reconciliations: Mapped[list[Reconciliation]] = relationship(back_populates="purchase_order")


class PurchaseOrderItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "purchase_order_items"
    __table_args__ = (
        UniqueConstraint(
            "purchase_order_id",
            "line_number",
            name="uq_purchase_order_items_po_line",
        ),
        CheckConstraint("line_number >= 1", name="line_number_positive"),
        CheckConstraint("ordered_quantity > 0", name="ordered_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
        CheckConstraint("tax_rate >= 0 AND tax_rate <= 100", name="tax_rate_range"),
        CheckConstraint("line_subtotal >= 0", name="line_subtotal_non_negative"),
        CheckConstraint("tax_amount >= 0", name="tax_amount_non_negative"),
        CheckConstraint("line_total >= 0", name="line_total_non_negative"),
    )

    purchase_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_orders.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sku: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="UNIT")
    ordered_quantity: Mapped[Decimal] = mapped_column(QUANTITY_PRECISION, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(
        TAX_RATE_PRECISION, nullable=False, default=Decimal("0")
    )
    line_subtotal: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False, default=Decimal("0"))
    line_total: Mapped[Decimal] = mapped_column(MONEY_PRECISION, nullable=False)

    purchase_order: Mapped[PurchaseOrder] = relationship(back_populates="items")
