from __future__ import annotations

import logging
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_db
from app.models import Invoice, Reconciliation
from app.models.enums import ReconciliationStatus
from app.schemas.reconciliation import (
    ApprovalRequest,
    DecisionResponse,
    DiscrepancyItemResponse,
    ReconciliationDetailResponse,
    ReconciliationDiscrepanciesResponse,
    RejectionRequest,
)
from app.services.approval import (
    ApprovalServiceError,
    approve_reconciliation,
    reject_reconciliation,
)
from app.services.reconciliation import ReconciliationConflictError, reconcile_invoice

logger = logging.getLogger("app.reconciliation")

router = APIRouter(prefix="/reconciliations", tags=["reconciliations"])

_REVIEWABLE_STATUSES = (
    ReconciliationStatus.MATCHED,
    ReconciliationStatus.DISCREPANCY_FOUND,
    ReconciliationStatus.PENDING_REVIEW,
)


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


def _to_reconciliation_response(rec: Reconciliation) -> ReconciliationDetailResponse:
    details = rec.comparison_details or {}
    raw_discrepancies = rec.discrepancy_summary if isinstance(rec.discrepancy_summary, list) else []
    discrepancies = [DiscrepancyItemResponse.model_validate(item) for item in raw_discrepancies]

    delivery_ids = [link.delivery_receipt_id for link in rec.delivery_links]
    if not delivery_ids and rec.delivery_receipt_id is not None:
        delivery_ids = [rec.delivery_receipt_id]

    return ReconciliationDetailResponse(
        id=rec.id,
        purchase_order_id=rec.purchase_order_id,
        invoice_id=rec.invoice_id,
        delivery_receipt_ids=delivery_ids,
        match_id=rec.match_id,
        status=rec.status,
        outcome=str(details.get("outcome", rec.status.value)),
        is_financially_valid=rec.is_financially_valid,
        is_current=rec.is_current,
        superseded_by_id=rec.superseded_by_id,
        discrepancy_count=rec.discrepancy_count,
        total_variance_amount=rec.total_variance_amount,
        reviewed_by=rec.reviewed_by,
        reviewed_at=rec.reviewed_at,
        review_reason=rec.review_reason,
        discrepancies=discrepancies,
        comparison_details=details,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


@router.get("", response_model=list[ReconciliationDetailResponse])
async def list_reconciliations(
    invoice_id: uuid.UUID | None = Query(default=None),
    document_id: uuid.UUID | None = Query(default=None),
    current_only: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> list[ReconciliationDetailResponse]:
    stmt = (
        select(Reconciliation)
        .options(selectinload(Reconciliation.delivery_links))
        .order_by(desc(Reconciliation.created_at), desc(Reconciliation.id))
        .limit(limit)
        .offset(offset)
    )
    if invoice_id is not None:
        stmt = stmt.where(Reconciliation.invoice_id == invoice_id)
    if document_id is not None:
        stmt = stmt.join(Invoice, Invoice.id == Reconciliation.invoice_id).where(
            Invoice.document_id == document_id
        )
    if current_only:
        stmt = stmt.where(Reconciliation.is_current.is_(True))

    rows = list((await db.execute(stmt)).scalars().all())
    return [_to_reconciliation_response(r) for r in rows]


@router.get("/pending", response_model=list[ReconciliationDetailResponse])
async def list_pending_reconciliations(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> list[ReconciliationDetailResponse]:
    """List current reconciliations awaiting human review (oldest first)."""
    stmt = (
        select(Reconciliation)
        .where(
            Reconciliation.is_current.is_(True),
            Reconciliation.status.in_(_REVIEWABLE_STATUSES),
        )
        .options(selectinload(Reconciliation.delivery_links))
        .order_by(Reconciliation.created_at.asc(), Reconciliation.id.asc())
        .limit(limit)
        .offset(offset)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [_to_reconciliation_response(r) for r in rows]


@router.get("/{reconciliation_id}", response_model=ReconciliationDetailResponse)
async def get_reconciliation(
    reconciliation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> ReconciliationDetailResponse | JSONResponse:
    stmt = (
        select(Reconciliation)
        .where(Reconciliation.id == reconciliation_id)
        .options(selectinload(Reconciliation.delivery_links))
    )
    rec = (await db.execute(stmt)).scalar_one_or_none()
    if rec is None:
        return _error_response(
            status.HTTP_404_NOT_FOUND,
            "RECONCILIATION_NOT_FOUND",
            "Reconciliation not found",
        )
    return _to_reconciliation_response(rec)


@router.get(
    "/{reconciliation_id}/discrepancies",
    response_model=ReconciliationDiscrepanciesResponse,
)
async def get_reconciliation_discrepancies(
    reconciliation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> ReconciliationDiscrepanciesResponse | JSONResponse:
    rec = (
        await db.execute(select(Reconciliation).where(Reconciliation.id == reconciliation_id))
    ).scalar_one_or_none()
    if rec is None:
        return _error_response(
            status.HTTP_404_NOT_FOUND,
            "RECONCILIATION_NOT_FOUND",
            "Reconciliation not found",
        )

    details = rec.comparison_details or {}
    raw_discrepancies = rec.discrepancy_summary if isinstance(rec.discrepancy_summary, list) else []
    return ReconciliationDiscrepanciesResponse(
        reconciliation_id=rec.id,
        invoice_id=rec.invoice_id,
        status=rec.status,
        outcome=str(details.get("outcome", rec.status.value)),
        discrepancy_count=rec.discrepancy_count,
        discrepancies=[DiscrepancyItemResponse.model_validate(item) for item in raw_discrepancies],
    )


@router.post(
    "/invoices/{invoice_id}",
    status_code=status.HTTP_201_CREATED,
    response_model=ReconciliationDetailResponse,
)
async def run_invoice_reconciliation(
    invoice_id: uuid.UUID,
    is_final_invoice: bool | None = Query(default=None),
    as_of_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationDetailResponse | JSONResponse:
    inv_stmt = (
        select(Invoice)
        .where(Invoice.id == invoice_id)
        .options(selectinload(Invoice.items))
    )
    try:
        invoice = (await db.execute(inv_stmt)).scalar_one_or_none()
        if invoice is None:
            return _error_response(
                status.HTTP_404_NOT_FOUND,
                "INVOICE_NOT_FOUND",
                "Invoice not found",
            )

        rec = await reconcile_invoice(
            db,
            invoice,
            is_final_invoice=is_final_invoice,
            as_of_date=as_of_date,
        )
        await db.commit()

        refreshed = (
            await db.execute(
                select(Reconciliation)
                .where(Reconciliation.id == rec.id)
                .options(selectinload(Reconciliation.delivery_links))
            )
        ).scalar_one()
        return _to_reconciliation_response(refreshed)
    except ReconciliationConflictError as exc:
        await db.rollback()
        return _error_response(
            status.HTTP_409_CONFLICT,
            "RECONCILIATION_CONFLICT",
            str(exc),
        )
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Database failure during reconciliation rerun (%s)", type(exc).__name__)
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "DATABASE_FAILURE",
            "Unable to complete reconciliation",
        )


@router.post(
    "/{reconciliation_id}/approve",
    status_code=status.HTTP_200_OK,
    response_model=DecisionResponse,
)
async def approve_reconciliation_endpoint(
    reconciliation_id: uuid.UUID,
    payload: ApprovalRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
) -> DecisionResponse | JSONResponse:
    if not idempotency_key or not idempotency_key.strip():
        return _error_response(
            status.HTTP_400_BAD_REQUEST,
            "MISSING_IDEMPOTENCY_KEY",
            "Idempotency-Key header is required",
        )
    try:
        outcome = await approve_reconciliation(
            db,
            reconciliation_id=reconciliation_id,
            idempotency_key=idempotency_key,
            reviewer=payload.reviewer,
            reason=payload.reason,
            override_discrepancies=payload.override_discrepancies,
        )
        return JSONResponse(status_code=outcome.status_code, content=outcome.body)
    except ApprovalServiceError as exc:
        await db.rollback()
        return _error_response(exc.status_code, exc.error_code, exc.message)
    except IntegrityError as exc:
        await db.rollback()
        logger.warning("Integrity conflict during approval (%s)", type(exc).__name__)
        return _error_response(
            status.HTTP_409_CONFLICT,
            "APPROVAL_CONFLICT",
            "Concurrent or duplicate approval blocked by database constraint",
        )
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Database failure during approval (%s)", type(exc).__name__)
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "DATABASE_FAILURE",
            "Unable to complete approval",
        )


@router.post(
    "/{reconciliation_id}/reject",
    status_code=status.HTTP_200_OK,
    response_model=DecisionResponse,
)
async def reject_reconciliation_endpoint(
    reconciliation_id: uuid.UUID,
    payload: RejectionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
) -> DecisionResponse | JSONResponse:
    if not idempotency_key or not idempotency_key.strip():
        return _error_response(
            status.HTTP_400_BAD_REQUEST,
            "MISSING_IDEMPOTENCY_KEY",
            "Idempotency-Key header is required",
        )
    try:
        outcome = await reject_reconciliation(
            db,
            reconciliation_id=reconciliation_id,
            idempotency_key=idempotency_key,
            reviewer=payload.reviewer,
            reason=payload.reason,
        )
        return JSONResponse(status_code=outcome.status_code, content=outcome.body)
    except ApprovalServiceError as exc:
        await db.rollback()
        return _error_response(exc.status_code, exc.error_code, exc.message)
    except IntegrityError as exc:
        await db.rollback()
        logger.warning("Integrity conflict during rejection (%s)", type(exc).__name__)
        return _error_response(
            status.HTTP_409_CONFLICT,
            "REJECTION_CONFLICT",
            "Concurrent or duplicate rejection blocked by database constraint",
        )
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Database failure during rejection (%s)", type(exc).__name__)
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "DATABASE_FAILURE",
            "Unable to complete rejection",
        )
