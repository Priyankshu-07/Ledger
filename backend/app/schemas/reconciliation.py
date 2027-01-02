from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import InvoiceStatus, ReconciliationStatus


class DiscrepancyItemResponse(BaseModel):
    code: str
    severity: str
    message: str
    explanation: str
    line_number: int | None = None
    sku: str | None = None
    expected: str | None = None
    actual: str | None = None
    variance: str | None = None


class ReconciliationDetailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    purchase_order_id: uuid.UUID | None
    invoice_id: uuid.UUID
    delivery_receipt_ids: list[uuid.UUID]
    match_id: uuid.UUID | None
    status: ReconciliationStatus
    outcome: str
    is_financially_valid: bool
    is_current: bool
    superseded_by_id: uuid.UUID | None = None
    discrepancy_count: int
    total_variance_amount: Decimal
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    review_reason: str | None = None
    discrepancies: list[DiscrepancyItemResponse]
    comparison_details: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class ReconciliationDiscrepanciesResponse(BaseModel):
    reconciliation_id: uuid.UUID
    invoice_id: uuid.UUID
    status: ReconciliationStatus
    outcome: str
    discrepancy_count: int
    discrepancies: list[DiscrepancyItemResponse]


class ApprovalRequest(BaseModel):
    reviewer: str = Field(min_length=1, max_length=100)
    reason: str | None = Field(default=None, max_length=1000)
    override_discrepancies: bool = False

    @field_validator("reviewer")
    @classmethod
    def _strip_reviewer(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reviewer cannot be blank")
        return cleaned


class RejectionRequest(BaseModel):
    reviewer: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reviewer", "reason")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("field cannot be blank")
        return cleaned


class DecisionResponse(BaseModel):
    reconciliation_id: uuid.UUID
    invoice_id: uuid.UUID
    purchase_order_id: uuid.UUID | None = None
    reconciliation_status: ReconciliationStatus
    invoice_status: InvoiceStatus
    reviewed_by: str
    reviewed_at: datetime
    review_reason: str | None = None
    audit_log_id: uuid.UUID
