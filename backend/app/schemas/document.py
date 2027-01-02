from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models.enums import DocumentProcessingStatus, DocumentType, JobStatus


class DocumentDetailResponse(BaseModel):
    """Public document metadata; intentionally omits internal filesystem storage_path."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    vendor_id: uuid.UUID | None
    document_type: DocumentType
    document_number: str | None
    original_filename: str
    file_hash: str
    mime_type: str
    file_size: int
    processing_status: DocumentProcessingStatus
    created_at: datetime
    updated_at: datetime


class DocumentStatusResponse(BaseModel):
    document_id: uuid.UUID
    processing_status: DocumentProcessingStatus
    latest_job_id: uuid.UUID | None = None
    latest_job_status: JobStatus | None = None
    last_error: str | None = None
    updated_at: datetime


class UploadResponse(BaseModel):
    document_id: uuid.UUID
    vendor_id: uuid.UUID
    document_type: DocumentType
    document_number: str
    original_filename: str
    file_hash: str
    file_size: int
    processing_status: DocumentProcessingStatus
    business_entity_id: uuid.UUID
    job_id: uuid.UUID
    reconciliation_id: uuid.UUID | None = None
    reconciliation_outcome: str | None = None
    discrepancy_count: int | None = None
