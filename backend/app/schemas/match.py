from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.models.enums import MatchMethod, MatchStatus


class MatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source_document_id: uuid.UUID
    candidate_document_id: uuid.UUID
    match_method: MatchMethod
    confidence_score: Decimal
    match_status: MatchStatus
    match_details: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
