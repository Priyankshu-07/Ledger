"""API v1 route aggregation."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.routes.audit import router as audit_router
from app.api.routes.health import router as health_router
from app.api.routes.reconciliation import router as reconciliation_router
from app.api.routes.uploads import router as uploads_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(uploads_router)
api_router.include_router(reconciliation_router)
api_router.include_router(audit_router)
