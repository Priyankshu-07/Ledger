from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, Enum, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.enums import DocumentProcessingStatus, DocumentType
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.job import Job
    from app.models.match import Match
    from app.models.vendor import Vendor


class Document(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Central uploaded document registry; file_hash deduplicates raw files."""

    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("file_hash", name="uq_documents_file_hash"),
        UniqueConstraint("storage_path", name="uq_documents_storage_path"),
        CheckConstraint("char_length(file_hash) = 64", name="file_hash_sha256_len"),
        CheckConstraint("file_hash ~ '^[0-9a-f]{64}$'", name="file_hash_sha256_hex"),
        CheckConstraint("file_size > 0", name="file_size_positive"),
    )

    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vendors.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    document_type: Mapped[DocumentType] = mapped_column(
        Enum(DocumentType, name="document_type_enum"),
        nullable=False,
        index=True,
    )
    document_number: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    original_filename: Mapped[str] = mapped_column(String(512), nullable=False)
    storage_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    processing_status: Mapped[DocumentProcessingStatus] = mapped_column(
        Enum(DocumentProcessingStatus, name="document_processing_status_enum"),
        nullable=False,
        default=DocumentProcessingStatus.UPLOADED,
        index=True,
    )

    vendor: Mapped[Vendor | None] = relationship(back_populates="documents")
    jobs: Mapped[list[Job]] = relationship(back_populates="document")
    outgoing_matches: Mapped[list[Match]] = relationship(
        back_populates="source_document",
        foreign_keys="Match.source_document_id",
    )
    incoming_matches: Mapped[list[Match]] = relationship(
        back_populates="candidate_document",
        foreign_keys="Match.candidate_document_id",
    )
