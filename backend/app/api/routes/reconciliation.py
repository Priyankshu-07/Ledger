from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_db
from app.models import Invoice, Reconciliation
from app.schemas.reconciliation import (
    DiscrepancyItemResponse,
    ReconciliationDetailResponse,
    ReconciliationDiscrepanciesResponse,
)
from app.services.reconciliation import reconcile_invoice

router = APIRouter(prefix="/reconciliations", tags=["reconciliations"])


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
        discrepancy_count=rec.discrepancy_count,
        total_variance_amount=rec.total_variance_amount,
        discrepancies=discrepancies,
        comparison_details=details,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


@router.get("/{reconciliation_id}", response_model=ReconciliationDetailResponse)
async def get_reconciliation(
    reconciliation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> ReconciliationDetailResponse:
    stmt = (
        select(Reconciliation)
        .where(Reconciliation.id == reconciliation_id)
        .options(selectinload(Reconciliation.delivery_links))
    )
    rec = (await db.execute(stmt)).scalar_one_or_none()
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reconciliation not found",
        )
    return _to_reconciliation_response(rec)


@router.get(
    "/{reconciliation_id}/discrepancies",
    response_model=ReconciliationDiscrepanciesResponse,
)
async def get_reconciliation_discrepancies(
    reconciliation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> ReconciliationDiscrepanciesResponse:
    rec = (
        await db.execute(select(Reconciliation).where(Reconciliation.id == reconciliation_id))
    ).scalar_one_or_none()
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reconciliation not found",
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
    is_final_invoice: bool = Query(default=False),
    as_of_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationDetailResponse:
    inv_stmt = (
        select(Invoice)
        .where(Invoice.id == invoice_id)
        .options(selectinload(Invoice.items))
    )
    invoice = (await db.execute(inv_stmt)).scalar_one_or_none()
    if invoice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")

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
