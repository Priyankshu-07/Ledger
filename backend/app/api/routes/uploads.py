from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from fastapi.responses import JSONResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, get_storage
from app.core.config import Settings, get_settings
from app.models import Document, Job
from app.models.enums import DocumentType
from app.schemas.document import DocumentDetailResponse, DocumentStatusResponse, UploadResponse
from app.services.ingestion import IngestionError, ingest_uploaded_document
from app.storage.base import StorageBackend

router = APIRouter(tags=["uploads", "documents"])

_CHUNK_SIZE = 64 * 1024


def _error_response(
    status_code: int,
    error_code: str,
    message: str,
    details: list[dict[str, object]] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": error_code,
            "message": message,
            "details": details or [],
        },
    )


async def _iter_upload_chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while True:
        chunk = await upload.read(_CHUNK_SIZE)
        if not chunk:
            break
        yield chunk


@router.post(
    "/uploads",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadResponse,
)
async def upload_document(
    file: UploadFile = File(...),
    document_type: DocumentType = Form(...),
    vendor_id: uuid.UUID = Form(...),
    as_of_date: date | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
    storage: StorageBackend = Depends(get_storage),
    settings: Settings = Depends(get_settings),
) -> UploadResponse | JSONResponse:
    try:
        result = await ingest_uploaded_document(
            db,
            storage,
            chunks=_iter_upload_chunks(file),
            original_filename=file.filename,
            content_type=file.content_type,
            document_type=document_type,
            vendor_id=vendor_id,
            settings=settings,
            as_of_date=as_of_date,
        )
    except IngestionError as exc:
        return _error_response(exc.status_code, exc.error_code, exc.message, exc.details)
    finally:
        await file.close()

    return UploadResponse(
        document_id=result.document.id,
        vendor_id=vendor_id,
        document_type=result.document.document_type,
        document_number=result.document.document_number or "",
        original_filename=result.document.original_filename,
        file_hash=result.document.file_hash,
        file_size=result.document.file_size,
        processing_status=result.document.processing_status,
        business_entity_id=result.business_entity_id,
        job_id=result.job.id,
        reconciliation_id=result.reconciliation_id,
        reconciliation_outcome=result.reconciliation_outcome,
        discrepancy_count=result.discrepancy_count,
    )


@router.get("/documents/{document_id}", response_model=DocumentDetailResponse)
async def get_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> DocumentDetailResponse | JSONResponse:
    doc = (
        await db.execute(select(Document).where(Document.id == document_id))
    ).scalar_one_or_none()
    if doc is None:
        return _error_response(status.HTTP_404_NOT_FOUND, "DOCUMENT_NOT_FOUND", "Document not found")
    return DocumentDetailResponse.model_validate(doc)


@router.get("/documents/{document_id}/status", response_model=DocumentStatusResponse)
async def get_document_status(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> DocumentStatusResponse | JSONResponse:
    doc = (
        await db.execute(select(Document).where(Document.id == document_id))
    ).scalar_one_or_none()
    if doc is None:
        return _error_response(status.HTTP_404_NOT_FOUND, "DOCUMENT_NOT_FOUND", "Document not found")

    latest_job = (
        await db.execute(
            select(Job)
            .where(Job.document_id == document_id)
            .order_by(desc(Job.created_at), desc(Job.id))
            .limit(1)
        )
    ).scalar_one_or_none()

    return DocumentStatusResponse(
        document_id=doc.id,
        processing_status=doc.processing_status,
        latest_job_id=latest_job.id if latest_job is not None else None,
        latest_job_status=latest_job.status if latest_job is not None else None,
        last_error=latest_job.last_error if latest_job is not None else None,
        updated_at=doc.updated_at,
    )
