from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.credit_note import CreditNote
    from app.models.delivery import DeliveryReceipt
    from app.models.document import Document
    from app.models.invoice import Invoice
    from app.models.purchase_order import PurchaseOrder


class Vendor(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "vendors"
    __table_args__ = (
        UniqueConstraint("gst_number", name="uq_vendors_gst_number"),
        CheckConstraint(
            "char_length(trim(vendor_name)) > 0",
            name="vendor_name_not_blank",
        ),
        CheckConstraint(
            "gst_number IS NULL OR (char_length(trim(gst_number)) >= 10 AND gst_number = upper(trim(gst_number)))",
            name="gst_number_format",
        ),
        CheckConstraint(
            "char_length(default_currency) = 3 AND default_currency = upper(default_currency)",
            name="default_currency_iso",
        ),
    )

    vendor_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    legal_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gst_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    documents: Mapped[list[Document]] = relationship(back_populates="vendor")
    purchase_orders: Mapped[list[PurchaseOrder]] = relationship(back_populates="vendor")
    invoices: Mapped[list[Invoice]] = relationship(back_populates="vendor")
    delivery_receipts: Mapped[list[DeliveryReceipt]] = relationship(back_populates="vendor")
    credit_notes: Mapped[list[CreditNote]] = relationship(back_populates="vendor")
