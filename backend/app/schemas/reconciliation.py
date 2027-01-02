from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.models.enums import ReconciliationStatus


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
