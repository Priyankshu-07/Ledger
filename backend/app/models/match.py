from __future__ import annotations

import uuid
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, Enum, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.enums import MatchMethod, MatchStatus
from app.models.mixins import SCORE_PRECISION, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.document import Document
    from app.models.reconciliation import Reconciliation


class Match(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Links two potentially related documents; kept separate from financial validation."""

    __tablename__ = "matches"
    __table_args__ = (
        UniqueConstraint(
            "source_document_id",
            "candidate_document_id",
            name="uq_matches_source_candidate",
        ),
        # Canonical pair index blocks reversed duplicates (A,B) and (B,A) while keeping direction intact.
        Index(
            "uq_matches_canonical_pair",
            text("least(source_document_id, candidate_document_id)"),
            text("greatest(source_document_id, candidate_document_id)"),
            unique=True,
        ),
        CheckConstraint(
            "source_document_id <> candidate_document_id",
            name="distinct_documents",
        ),
        CheckConstraint(
            "confidence_score >= 0 AND confidence_score <= 1",
            name="confidence_score_range",
        ),
    )

    source_document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    candidate_document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    match_method: Mapped[MatchMethod] = mapped_column(
        Enum(MatchMethod, name="match_method_enum"),
        nullable=False,
    )
    confidence_score: Mapped[Decimal] = mapped_column(SCORE_PRECISION, nullable=False)
    match_status: Mapped[MatchStatus] = mapped_column(
        Enum(MatchStatus, name="match_status_enum"),
        nullable=False,
        default=MatchStatus.PROPOSED,
        index=True,
    )
    match_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    source_document: Mapped[Document] = relationship(
        back_populates="outgoing_matches",
        foreign_keys=[source_document_id],
    )
    candidate_document: Mapped[Document] = relationship(
        back_populates="incoming_matches",
        foreign_keys=[candidate_document_id],
    )
    reconciliations: Mapped[list[Reconciliation]] = relationship(back_populates="match")
