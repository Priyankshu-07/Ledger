from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.enums import ReconciliationStatus
from app.models.mixins import MONEY_PRECISION, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.delivery import DeliveryReceipt
    from app.models.invoice import Invoice
    from app.models.match import Match
    from app.models.purchase_order import PurchaseOrder


class Reconciliation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Stores deterministic financial validation and review outcomes."""

    __tablename__ = "reconciliations"
    __table_args__ = (
        CheckConstraint("discrepancy_count >= 0", name="discrepancy_count_non_negative"),
        # An invoice can have multiple historical/rejected attempts, but at most one APPROVED record.
        Index(
            "uq_reconciliations_approved_invoice",
            "invoice_id",
            unique=True,
            postgresql_where=text("status = 'APPROVED'"),
        ),
        # At most one active (current) reconciliation per invoice; prior runs remain in history.
        Index(
            "uq_reconciliations_current_invoice",
            "invoice_id",
            unique=True,
            postgresql_where=text("is_current = true"),
        ),
    )

    purchase_order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_orders.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Kept nullable for single-delivery convenience; multi-delivery matches use reconciliation_deliveries.
    delivery_receipt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("delivery_receipts.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    match_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("matches.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    status: Mapped[ReconciliationStatus] = mapped_column(
        Enum(ReconciliationStatus, name="reconciliation_status_enum"),
        nullable=False,
        default=ReconciliationStatus.PENDING_REVIEW,
        index=True,
    )
    is_financially_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_current: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        index=True,
    )
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reconciliations.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    discrepancy_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_variance_amount: Mapped[Decimal] = mapped_column(
        MONEY_PRECISION,
        nullable=False,
        default=Decimal("0"),
    )
    discrepancy_summary: Mapped[list[dict[str, Any]] | dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    comparison_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    purchase_order: Mapped[PurchaseOrder | None] = relationship(back_populates="reconciliations")
    invoice: Mapped[Invoice] = relationship(back_populates="reconciliations")
    delivery_receipt: Mapped[DeliveryReceipt | None] = relationship(
        back_populates="reconciliations"
    )
    delivery_links: Mapped[list[ReconciliationDelivery]] = relationship(
        back_populates="reconciliation"
    )
    delivery_receipts: Mapped[list[DeliveryReceipt]] = relationship(
        secondary="reconciliation_deliveries",
        viewonly=True,
    )
    match: Mapped[Match | None] = relationship(back_populates="reconciliations")


class ReconciliationDelivery(UUIDPrimaryKeyMixin, Base):
    """Associates a reconciliation with one or more partial delivery receipts."""

    __tablename__ = "reconciliation_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "reconciliation_id",
            "delivery_receipt_id",
            name="uq_reconciliation_deliveries_pair",
        ),
    )

    reconciliation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reconciliations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    delivery_receipt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("delivery_receipts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    reconciliation: Mapped[Reconciliation] = relationship(back_populates="delivery_links")
    delivery_receipt: Mapped[DeliveryReceipt] = relationship(back_populates="reconciliation_links")
