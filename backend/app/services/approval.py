from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ledger.state_machine import InvalidStateTransitionError, transition_status
from app.models import IdempotencyKey, Invoice, PurchaseOrder, Reconciliation
from app.models.enums import InvoiceStatus, ReconciliationStatus
from app.services.audit import record_audit_event
from app.services.reconciliation import TERMINAL_INVOICE_STATUSES, refresh_po_invoicing_status

_IDEMPOTENCY_TTL = timedelta(hours=24)


class ApprovalServiceError(Exception):
    def __init__(self, message: str, *, status_code: int, error_code: str) -> None:
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class DecisionOutcome:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


def _compute_request_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _format_unauthenticated_actor(reviewer: str) -> str:
    cleaned = reviewer.strip()
    if not cleaned:
        raise ApprovalServiceError(
            "Reviewer identifier cannot be blank",
            status_code=422,
            error_code="INVALID_REVIEWER",
        )
    # Prefix explicitly marks pre-M7 reviewer labels as unauthenticated client input.
    return f"declared:{cleaned}"[:128]


async def _claim_idempotency_key(
    session: AsyncSession,
    *,
    operation: str,
    target_id: uuid.UUID,
    idempotency_key: str,
    request_hash: str,
) -> tuple[IdempotencyKey | None, DecisionOutcome | None]:
    cleaned_key = idempotency_key.strip()
    if not cleaned_key or len(cleaned_key) > 128:
        raise ApprovalServiceError(
            "Idempotency-Key header must be a non-blank string up to 128 characters",
            status_code=400,
            error_code="INVALID_IDEMPOTENCY_KEY",
        )

    now = datetime.now(UTC)
    stmt = (
        pg_insert(IdempotencyKey)
        .values(
            id=uuid.uuid4(),
            operation=operation,
            target_id=target_id,
            idempotency_key=cleaned_key,
            request_hash=request_hash,
            expires_at=now + _IDEMPOTENCY_TTL,
        )
        .on_conflict_do_nothing(constraint="uq_idempotency_keys_scope_key")
    )
    await session.execute(stmt)

    row = (
        await session.execute(
            select(IdempotencyKey)
            .where(
                IdempotencyKey.operation == operation,
                IdempotencyKey.target_id == target_id,
                IdempotencyKey.idempotency_key == cleaned_key,
            )
            .with_for_update()
        )
    ).scalar_one()

    if row.response_status is not None and row.response_body is not None:
        if row.request_hash != request_hash:
            raise ApprovalServiceError(
                "Idempotency-Key was already used with a different request payload",
                status_code=409,
                error_code="IDEMPOTENCY_KEY_CONFLICT",
            )
        return None, DecisionOutcome(
            status_code=row.response_status,
            body=row.response_body,
            replayed=True,
        )

    return row, None


async def _lock_entities_in_order(
    session: AsyncSession,
    reconciliation_id: uuid.UUID,
) -> tuple[PurchaseOrder | None, Invoice, Reconciliation]:
    """Acquire row locks in LOCK_ACQUISITION_ORDER: purchase_orders -> invoices -> reconciliations."""
    header = (
        await session.execute(
            select(
                Reconciliation.id,
                Reconciliation.purchase_order_id,
                Reconciliation.invoice_id,
            ).where(Reconciliation.id == reconciliation_id)
        )
    ).one_or_none()
    if header is None:
        raise ApprovalServiceError(
            "Reconciliation not found",
            status_code=404,
            error_code="RECONCILIATION_NOT_FOUND",
        )

    _, target_po_id, invoice_id = header
    po: PurchaseOrder | None = None
    invoice: Invoice | None = None

    for _attempt in range(2):
        if target_po_id is not None:
            po = (
                await session.execute(
                    select(PurchaseOrder)
                    .where(PurchaseOrder.id == target_po_id)
                    .options(selectinload(PurchaseOrder.items))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            invoice = (
                await session.execute(
                    select(Invoice)
                    .where(Invoice.id == invoice_id)
                    .with_for_update()
                )
            ).scalar_one()
            break

        sp = await session.begin_nested()
        candidate_inv = (
            await session.execute(
                select(Invoice)
                .where(Invoice.id == invoice_id)
                .with_for_update()
            )
        ).scalar_one()
        if candidate_inv.purchase_order_id is not None:
            target_po_id = candidate_inv.purchase_order_id
            await sp.rollback()
            continue
        await sp.commit()
        invoice = candidate_inv
        break

    assert invoice is not None
    reconciliation = (
        await session.execute(
            select(Reconciliation)
            .where(Reconciliation.id == reconciliation_id)
            .with_for_update()
        )
    ).scalar_one()

    return po, invoice, reconciliation


async def _apply_human_decision(
    session: AsyncSession,
    *,
    reconciliation_id: uuid.UUID,
    operation: str,
    idempotency_key: str,
    reviewer: str,
    reason: str | None,
    override_discrepancies: bool,
    target_rec_status: ReconciliationStatus,
    target_inv_status: InvoiceStatus,
    audit_action: str,
) -> DecisionOutcome:
    actor_id = _format_unauthenticated_actor(reviewer)
    cleaned_reason = reason.strip() if reason and reason.strip() else None

    request_hash = _compute_request_hash(
        {
            "operation": operation,
            "reconciliation_id": str(reconciliation_id),
            "reviewer": reviewer.strip(),
            "reason": cleaned_reason,
            "override_discrepancies": override_discrepancies,
        }
    )

    claimed_key, cached = await _claim_idempotency_key(
        session,
        operation=operation,
        target_id=reconciliation_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if cached is not None:
        return cached
    assert claimed_key is not None

    po, invoice, reconciliation = await _lock_entities_in_order(session, reconciliation_id)

    if not reconciliation.is_current:
        raise ApprovalServiceError(
            "Cannot review a superseded reconciliation record",
            status_code=409,
            error_code="RECONCILIATION_SUPERSEDED",
        )

    if reconciliation.status in {ReconciliationStatus.APPROVED, ReconciliationStatus.REJECTED}:
        raise ApprovalServiceError(
            f"Reconciliation has already been finalized as {reconciliation.status.value}",
            status_code=409,
            error_code="RECONCILIATION_ALREADY_FINALIZED",
        )

    if invoice.status in TERMINAL_INVOICE_STATUSES:
        raise ApprovalServiceError(
            f"Invoice is already in terminal status {invoice.status.value}",
            status_code=409,
            error_code="INVOICE_ALREADY_FINALIZED",
        )

    if target_rec_status == ReconciliationStatus.APPROVED:
        has_discrepancy = (
            reconciliation.status == ReconciliationStatus.DISCREPANCY_FOUND
            or not reconciliation.is_financially_valid
        )
        if has_discrepancy and (not override_discrepancies or not cleaned_reason):
            raise ApprovalServiceError(
                "Approving a reconciliation with discrepancies requires override_discrepancies=true and a non-blank reason",
                status_code=409,
                error_code="DISCREPANCY_OVERRIDE_REQUIRED",
            )
    else:
        if not cleaned_reason:
            raise ApprovalServiceError(
                "Rejection requires a non-blank reason",
                status_code=422,
                error_code="REJECTION_REASON_REQUIRED",
            )

    before_state = {
        "reconciliation_status": reconciliation.status.value,
        "invoice_status": invoice.status.value,
        "po_invoicing_status": po.invoicing_status.value if po is not None else None,
        "reviewed_by": reconciliation.reviewed_by,
        "reviewed_at": reconciliation.reviewed_at.isoformat() if reconciliation.reviewed_at else None,
        "review_reason": reconciliation.review_reason,
    }

    try:
        reconciliation.status = transition_status(reconciliation.status, target_rec_status)
        invoice.status = transition_status(invoice.status, target_inv_status)
    except InvalidStateTransitionError as exc:
        raise ApprovalServiceError(
            str(exc),
            status_code=409,
            error_code="INVALID_STATE_TRANSITION",
        ) from exc

    now = datetime.now(UTC)
    reconciliation.reviewed_by = actor_id
    reconciliation.reviewed_at = now
    reconciliation.review_reason = cleaned_reason

    await session.flush()
    if po is not None:
        await refresh_po_invoicing_status(session, po)

    after_state = {
        "reconciliation_status": reconciliation.status.value,
        "invoice_status": invoice.status.value,
        "po_invoicing_status": po.invoicing_status.value if po is not None else None,
        "reviewed_by": reconciliation.reviewed_by,
        "reviewed_at": now.isoformat(),
        "review_reason": reconciliation.review_reason,
    }

    audit_entry = await record_audit_event(
        session,
        actor_id=actor_id,
        entity_type="reconciliation",
        entity_id=reconciliation.id,
        action=audit_action,
        before_state=before_state,
        after_state=after_state,
        reason=cleaned_reason,
        audit_metadata={
            "auth_mode": "unauthenticated_m3",
            "declared_reviewer": reviewer.strip(),
            "invoice_id": str(invoice.id),
            "purchase_order_id": str(po.id) if po is not None else None,
            "override_discrepancies": override_discrepancies,
            "idempotency_key": claimed_key.idempotency_key,
        },
    )

    body = {
        "reconciliation_id": str(reconciliation.id),
        "invoice_id": str(invoice.id),
        "purchase_order_id": str(po.id) if po is not None else None,
        "reconciliation_status": reconciliation.status.value,
        "invoice_status": invoice.status.value,
        "reviewed_by": reconciliation.reviewed_by,
        "reviewed_at": now.isoformat(),
        "review_reason": reconciliation.review_reason,
        "audit_log_id": str(audit_entry.id),
    }

    claimed_key.response_status = 200
    claimed_key.response_body = body
    await session.commit()

    return DecisionOutcome(status_code=200, body=body, replayed=False)


async def approve_reconciliation(
    session: AsyncSession,
    *,
    reconciliation_id: uuid.UUID,
    idempotency_key: str,
    reviewer: str,
    reason: str | None = None,
    override_discrepancies: bool = False,
) -> DecisionOutcome:
    """Atomically approve a current reconciliation and its invoice, with audit & idempotency."""
    return await _apply_human_decision(
        session,
        reconciliation_id=reconciliation_id,
        operation="RECONCILIATION_APPROVE",
        idempotency_key=idempotency_key,
        reviewer=reviewer,
        reason=reason,
        override_discrepancies=override_discrepancies,
        target_rec_status=ReconciliationStatus.APPROVED,
        target_inv_status=InvoiceStatus.APPROVED,
        audit_action="APPROVE_RECONCILIATION",
    )


async def reject_reconciliation(
    session: AsyncSession,
    *,
    reconciliation_id: uuid.UUID,
    idempotency_key: str,
    reviewer: str,
    reason: str,
) -> DecisionOutcome:
    """Atomically reject a current reconciliation and its invoice, recording mandatory reason."""
    return await _apply_human_decision(
        session,
        reconciliation_id=reconciliation_id,
        operation="RECONCILIATION_REJECT",
        idempotency_key=idempotency_key,
        reviewer=reviewer,
        reason=reason,
        override_discrepancies=False,
        target_rec_status=ReconciliationStatus.REJECTED,
        target_inv_status=InvoiceStatus.REJECTED,
        audit_action="REJECT_RECONCILIATION",
    )
