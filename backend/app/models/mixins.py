from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

MONEY_PRECISION = Numeric(18, 4)
QUANTITY_PRECISION = Numeric(18, 4)
TAX_RATE_PRECISION = Numeric(7, 4)
FX_RATE_PRECISION = Numeric(18, 8)
SCORE_PRECISION = Numeric(5, 4)


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class FXSnapshotMixin:
    """Stores transaction currency and a frozen base-currency FX snapshot."""

    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    fx_rate: Mapped[Decimal] = mapped_column(
        FX_RATE_PRECISION,
        nullable=False,
        default=Decimal("1.00000000"),
    )
    fx_rate_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    fx_rate_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
