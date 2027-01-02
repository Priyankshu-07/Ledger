from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.extraction.router import CSVValidationError, UnsupportedFormatError, extract_document
from app.ledger.state_machine import transition_status
from app.models import (
    DeliveryItem,
    DeliveryReceipt,
    Document,
    Invoice,
    InvoiceItem,
    Job,
    PurchaseOrder,
    PurchaseOrderItem,
    Vendor,
)
from app.models.enums import DocumentProcessingStatus, DocumentType, JobStatus
from app.schemas.extraction import (
    ExtractedDeliveryReceipt,
    ExtractedInvoice,
    ExtractedPurchaseOrder,
    RowValidationError,
)
from app.services.reconciliation import (
    link_unlinked_documents_for_po,
    reconcile_delivery_against_po,
    reconcile_invoice,
)
from app.storage.base import (
    EmptyFileError,
    FileTooLargeError,
    StagedFile,
    StorageBackend,
    StorageError,
    StoredFile,
)

logger = logging.getLogger("app.ingestion")


class IngestionError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_code: str,
        details: list[dict[str, object]] | None = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details or []
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class IngestionResult:
    document: Document
    job: Job
    business_entity_id: uuid.UUID
    reconciliation_id: uuid.UUID | None = None
    reconciliation_outcome: str | None = None
    discrepancy_count: int | None = None


def sanitize_original_filename(raw_filename: str | None) -> tuple[str, str]:
    """Strip any directory components from user-supplied filenames and return (name, ext)."""
    if not raw_filename or not raw_filename.strip():
        raise IngestionError(
            "Uploaded file must include a filename",
            status_code=400,
            error_code="INVALID_FILENAME",
        )
    cleaned = Path(raw_filename.replace("\\", "/")).name.strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned:
        raise IngestionError(
            "Invalid filename",
            status_code=400,
            error_code="INVALID_FILENAME",
        )
    ext = Path(cleaned).suffix.lower()
    return cleaned[:512], ext


def _classify_integrity_error(exc: IntegrityError) -> IngestionError:
    """Classify PostgreSQL IntegrityError using SQLSTATE and constraint_name first."""
    orig = getattr(exc, "orig", exc)
    sqlstate = getattr(orig, "sqlstate", None)
    constraint = (getattr(orig, "constraint_name", None) or "").lower()
    fallback_text = str(orig).lower()
    target = constraint or fallback_text

    if sqlstate == "23514":
        return IngestionError(
            "Document data violates a financial or structural validation constraint",
            status_code=422,
            error_code="CHECK_CONSTRAINT_VIOLATION",
        )

    if sqlstate == "23505" or "unique" in fallback_text or "duplicate key" in fallback_text:
        if "uq_documents_file_hash" in target or "file_hash" in target:
            return IngestionError(
                "An identical file has already been uploaded",
                status_code=409,
                error_code="DUPLICATE_FILE",
            )
        if "uq_invoices_vendor_invoice_number" in target:
            return IngestionError(
                "An invoice with this invoice number already exists for this vendor",
                status_code=409,
                error_code="DUPLICATE_INVOICE",
            )
        if "uq_purchase_orders_vendor_po_number" in target:
            return IngestionError(
                "A purchase order with this PO number already exists for this vendor",
                status_code=409,
                error_code="DUPLICATE_PURCHASE_ORDER",
            )
        if "uq_delivery_receipts_vendor_delivery_number" in target:
            return IngestionError(
                "A delivery receipt with this delivery number already exists for this vendor",
                status_code=409,
                error_code="DUPLICATE_DELIVERY_RECEIPT",
            )

    return IngestionError(
        "Database integrity constraint prevented saving this document",
        status_code=409,
        error_code="INTEGRITY_CONFLICT",
    )


def _format_row_errors(errors: list[RowValidationError]) -> list[dict[str, object]]:
    return [e.model_dump() for e in errors]


async def ingest_uploaded_document(
    session: AsyncSession,
    storage: StorageBackend,
    *,
    chunks: AsyncIterator[bytes],
    original_filename: str | None,
    content_type: str | None,
    document_type: DocumentType,
    vendor_id: uuid.UUID,
    settings: Settings,
    as_of_date: date | None = None,
) -> IngestionResult:
    """Validate, stage, parse, commit to storage, persist to DB, and reconcile an uploaded CSV."""
    safe_name, extension = sanitize_original_filename(original_filename)

    allowed_exts = {e.lower() for e in settings.ALLOWED_UPLOAD_EXTENSIONS}
    if extension not in allowed_exts:
        raise IngestionError(
            f"Unsupported file extension {extension!r}; allowed: {', '.join(sorted(allowed_exts))}",
            status_code=415,
            error_code="UNSUPPORTED_FILE_TYPE",
        )

    mime = (content_type or "application/octet-stream").split(";")[0].strip().lower()
    allowed_mimes = {m.lower() for m in settings.ALLOWED_UPLOAD_MIME_TYPES}
    if mime not in allowed_mimes:
        raise IngestionError(
            f"Unsupported MIME type {mime!r}",
            status_code=415,
            error_code="UNSUPPORTED_MIME_TYPE",
        )

    # Validate vendor existence before touching disk storage.
    try:
        vendor = (
            await session.execute(select(Vendor).where(Vendor.id == vendor_id))
        ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        logger.error("Database error during vendor lookup (%s)", type(exc).__name__)
        raise IngestionError(
            "Unable to verify vendor",
            status_code=500,
            error_code="DATABASE_FAILURE",
        ) from exc

    if vendor is None:
        raise IngestionError(
            "Specified vendor does not exist",
            status_code=404,
            error_code="VENDOR_NOT_FOUND",
        )

    # Stage upload into temp directory first; validate CSV before promoting to final storage.
    staged: StagedFile | None = None
    stored: StoredFile | None = None
    try:
        staged = await storage.stage_stream(
            chunks,
            extension=extension,
            max_bytes=settings.MAX_UPLOAD_SIZE_BYTES,
        )
    except EmptyFileError as exc:
        raise IngestionError(str(exc), status_code=400, error_code="EMPTY_FILE") from exc
    except FileTooLargeError as exc:
        raise IngestionError(str(exc), status_code=413, error_code="FILE_TOO_LARGE") from exc
    except StorageError as exc:
        logger.error("Storage failure during upload staging (%s)", type(exc).__name__)
        raise IngestionError(
            "Unable to store uploaded file",
            status_code=500,
            error_code="STORAGE_FAILURE",
        ) from exc

    try:
        raw_bytes = await storage.read_staged_bytes(staged)
        try:
            extracted = extract_document(
                raw_bytes,
                extension=extension,
                document_type=document_type,
            )
        except UnsupportedFormatError as exc:
            raise IngestionError(
                str(exc),
                status_code=415,
                error_code="UNSUPPORTED_FILE_TYPE",
            ) from exc
        except CSVValidationError as exc:
            raise IngestionError(
                exc.message,
                status_code=422,
                error_code="CSV_VALIDATION_ERROR",
                details=_format_row_errors(exc.errors),
            ) from exc

        # File is validated; atomically promote from temp to final upload storage.
        stored = await storage.commit_staged(staged)
        staged = None

        now = datetime.now(UTC)
        doc_number = (
            extracted.po_number
            if isinstance(extracted, ExtractedPurchaseOrder)
            else extracted.invoice_number
            if isinstance(extracted, ExtractedInvoice)
            else extracted.delivery_number
        )

        document = Document(
            vendor_id=vendor.id,
            document_type=document_type,
            document_number=doc_number,
            original_filename=safe_name,
            storage_path=stored.storage_key,
            file_hash=stored.file_hash,
            mime_type=mime,
            file_size=stored.file_size,
            processing_status=DocumentProcessingStatus.UPLOADED,
        )
        session.add(document)
        await session.flush()

        job = Job(
            document_id=document.id,
            job_type="INGEST_CSV",
            status=JobStatus.PENDING,
            payload={"document_type": document_type.value},
        )
        session.add(job)
        await session.flush()

        document.processing_status = transition_status(
            document.processing_status,
            DocumentProcessingStatus.PROCESSING,
        )
        job.status = transition_status(job.status, JobStatus.PROCESSING)
        job.attempt_count = 1
        job.started_at = now

        reconciliation_id: uuid.UUID | None = None
        reconciliation_outcome: str | None = None
        discrepancy_count: int | None = None

        if isinstance(extracted, ExtractedPurchaseOrder):
            po = PurchaseOrder(
                vendor_id=vendor.id,
                document_id=document.id,
                po_number=extracted.po_number,
                order_date=extracted.order_date,
                expected_delivery_date=extracted.expected_delivery_date,
                currency=extracted.currency,
                base_currency=extracted.base_currency,
                fx_rate=extracted.fx_rate,
                fx_rate_date=extracted.fx_rate_date,
                fx_rate_source=extracted.fx_rate_source,
                subtotal=extracted.subtotal,
                tax_amount=extracted.tax_amount,
                total_amount=extracted.total_amount,
                base_subtotal=extracted.base_subtotal,
                base_tax_amount=extracted.base_tax_amount,
                base_total_amount=extracted.base_total_amount,
                notes=extracted.notes,
                items=[
                    PurchaseOrderItem(
                        line_number=item.line_number,
                        sku=item.sku,
                        description=item.description,
                        unit=item.unit,
                        ordered_quantity=item.ordered_quantity,
                        unit_price=item.unit_price,
                        tax_rate=item.tax_rate,
                        line_subtotal=item.line_subtotal,
                        tax_amount=item.tax_amount,
                        line_total=item.line_total,
                    )
                    for item in extracted.items
                ],
            )
            session.add(po)
            await session.flush()
            # Link any previously uploaded delivery receipts or unmatched invoices referencing this PO.
            await link_unlinked_documents_for_po(session, po)
            business_entity_id = po.id

        elif isinstance(extracted, ExtractedDeliveryReceipt):
            delivery = DeliveryReceipt(
                vendor_id=vendor.id,
                document_id=document.id,
                delivery_number=extracted.delivery_number,
                po_number_ref=extracted.po_number_ref,
                delivery_date=extracted.delivery_date,
                notes=extracted.notes,
                items=[
                    DeliveryItem(
                        line_number=item.line_number,
                        sku=item.sku,
                        description=item.description,
                        unit=item.unit,
                        received_quantity=item.received_quantity,
                        damaged_quantity=item.damaged_quantity,
                    )
                    for item in extracted.items
                ],
            )
            session.add(delivery)
            await session.flush()
            await reconcile_delivery_against_po(session, delivery)
            business_entity_id = delivery.id

        elif isinstance(extracted, ExtractedInvoice):
            inv_items = [
                InvoiceItem(
                    line_number=item.line_number,
                    sku=item.sku,
                    description=item.description,
                    unit=item.unit,
                    invoiced_quantity=item.invoiced_quantity,
                    unit_price=item.unit_price,
                    tax_rate=item.tax_rate,
                    line_subtotal=item.line_subtotal,
                    tax_amount=item.tax_amount,
                    line_total=item.line_total,
                )
                for item in extracted.items
            ]
            invoice = Invoice(
                vendor_id=vendor.id,
                document_id=document.id,
                invoice_number=extracted.invoice_number,
                po_number_ref=extracted.po_number_ref,
                invoice_date=extracted.invoice_date,
                due_date=extracted.due_date,
                is_final_invoice=extracted.is_final_invoice,
                currency=extracted.currency,
                base_currency=extracted.base_currency,
                fx_rate=extracted.fx_rate,
                fx_rate_date=extracted.fx_rate_date,
                fx_rate_source=extracted.fx_rate_source,
                subtotal=extracted.subtotal,
                tax_amount=extracted.tax_amount,
                total_amount=extracted.total_amount,
                base_subtotal=extracted.base_subtotal,
                base_tax_amount=extracted.base_tax_amount,
                base_total_amount=extracted.base_total_amount,
                items=inv_items,
            )
            session.add(invoice)
            await session.flush()

            explicit_po_line_nums = {
                db_item.id: ext_item.po_line_number
                for db_item, ext_item in zip(inv_items, extracted.items, strict=True)
                if ext_item.po_line_number is not None
            }
            rec = await reconcile_invoice(
                session,
                invoice,
                is_final_invoice=extracted.is_final_invoice,
                as_of_date=as_of_date,
                explicit_po_line_numbers=explicit_po_line_nums or None,
            )
            business_entity_id = invoice.id
            reconciliation_id = rec.id
            reconciliation_outcome = (rec.comparison_details or {}).get("outcome")
            discrepancy_count = rec.discrepancy_count
        else:
            raise IngestionError(
                "Unsupported document type",
                status_code=422,
                error_code="UNSUPPORTED_DOCUMENT_TYPE",
            )

        document.processing_status = transition_status(
            document.processing_status,
            DocumentProcessingStatus.EXTRACTED,
        )
        job.status = transition_status(job.status, JobStatus.COMPLETED)
        job.completed_at = datetime.now(UTC)

        await session.commit()
        return IngestionResult(
            document=document,
            job=job,
            business_entity_id=business_entity_id,
            reconciliation_id=reconciliation_id,
            reconciliation_outcome=reconciliation_outcome,
            discrepancy_count=discrepancy_count,
        )
    except IngestionError:
        await session.rollback()
        if staged is not None:
            storage.cleanup_staged(staged)
        if stored is not None:
            storage.delete(stored.storage_key)
        raise
    except IntegrityError as exc:
        await session.rollback()
        if staged is not None:
            storage.cleanup_staged(staged)
        if stored is not None:
            storage.delete(stored.storage_key)
        raise _classify_integrity_error(exc) from exc
    except (SQLAlchemyError, StorageError) as exc:
        await session.rollback()
        if staged is not None:
            storage.cleanup_staged(staged)
        if stored is not None:
            storage.delete(stored.storage_key)
        logger.error("Database/storage error during ingestion (%s)", type(exc).__name__)
        raise IngestionError(
            "Unable to persist uploaded document",
            status_code=500,
            error_code="DATABASE_FAILURE",
        ) from exc
    except Exception as exc:
        await session.rollback()
        if staged is not None:
            storage.cleanup_staged(staged)
        if stored is not None:
            storage.delete(stored.storage_key)
        logger.error("Unexpected error during ingestion (%s)", type(exc).__name__)
        raise IngestionError(
            "Unexpected error while processing uploaded document",
            status_code=500,
            error_code="INTERNAL_ERROR",
        ) from exc
