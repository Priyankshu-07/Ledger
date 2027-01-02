from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog


async def record_audit_event(
    session: AsyncSession,
    *,
    actor_id: str,
    entity_type: str,
    entity_id: uuid.UUID,
    action: str,
    before_state: dict[str, Any] | None,
    after_state: dict[str, Any] | None,
    reason: str | None = None,
    audit_metadata: dict[str, Any] | None = None,
) -> AuditLog:
    """Append an immutable audit log entry within the caller's active transaction."""
    entry = AuditLog(
        actor_id=actor_id,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        before_state=before_state,
        after_state=after_state,
        reason=reason,
        audit_metadata=audit_metadata,
    )
    session.add(entry)
    await session.flush()
    return entry
