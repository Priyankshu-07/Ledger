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
from app.models.enums import DeliveryStatus
from app.models.mixins import QUANTITY_PRECISION, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.document import Document
    from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
    from app.models.reconciliation import Reconciliation, ReconciliationDelivery
    from app.models.vendor import Vendor


class DeliveryReceipt(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "delivery_receipts"
    __table_args__ = (
        UniqueConstraint(
            "vendor_id",
            "delivery_number",
            name="uq_delivery_receipts_vendor_delivery_number",
        ),
        Index(
            "uq_delivery_receipts_vendor_delivery_number_norm",
            "vendor_id",
            text("upper(regexp_replace(btrim(delivery_number), '\\s+', ' ', 'g'))"),
            unique=True,
        ),
        CheckConstraint(
            "char_length(trim(delivery_number)) > 0",
            name="delivery_number_not_blank",
        ),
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
    delivery_number: Mapped[str] = mapped_column(String(128), nullable=False)
    po_number_ref: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    delivery_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[DeliveryStatus] = mapped_column(
        Enum(DeliveryStatus, name="delivery_status_enum"),
        nullable=False,
        default=DeliveryStatus.RECORDED,
        index=True,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    vendor: Mapped[Vendor] = relationship(back_populates="delivery_receipts")
    purchase_order: Mapped[PurchaseOrder | None] = relationship(back_populates="delivery_receipts")
    document: Mapped[Document | None] = relationship()
    items: Mapped[list[DeliveryItem]] = relationship(
        back_populates="delivery_receipt",
        order_by="DeliveryItem.line_number",
    )
    reconciliations: Mapped[list[Reconciliation]] = relationship(back_populates="delivery_receipt")
    reconciliation_links: Mapped[list[ReconciliationDelivery]] = relationship(
        back_populates="delivery_receipt"
    )


class DeliveryItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "delivery_items"
    __table_args__ = (
        UniqueConstraint(
            "delivery_receipt_id",
            "line_number",
            name="uq_delivery_items_receipt_line",
        ),
        CheckConstraint("line_number >= 1", name="line_number_positive"),
        CheckConstraint("received_quantity >= 0", name="received_quantity_non_negative"),
        CheckConstraint("damaged_quantity >= 0", name="damaged_quantity_non_negative"),
        CheckConstraint("damaged_quantity <= received_quantity", name="damaged_le_received"),
    )

    delivery_receipt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("delivery_receipts.id", ondelete="RESTRICT"),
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
    received_quantity: Mapped[Decimal] = mapped_column(QUANTITY_PRECISION, nullable=False)
    damaged_quantity: Mapped[Decimal] = mapped_column(
        QUANTITY_PRECISION, nullable=False, default=Decimal("0")
    )

    delivery_receipt: Mapped[DeliveryReceipt] = relationship(back_populates="items")
    purchase_order_item: Mapped[PurchaseOrderItem | None] = relationship()
