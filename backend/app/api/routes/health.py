"""Health-check endpoints for application and PostgreSQL availability."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.database import check_database_connection

logger = logging.getLogger("app.health")

router = APIRouter(tags=["health"])


@router.get("/health", status_code=status.HTTP_200_OK)
async def health_check() -> dict[str, str]:
    """Check application process availability."""
    return {
        "status": "healthy",
        "service": "ledger",
    }


@router.get("/health/db", status_code=status.HTTP_200_OK, response_model=None)
async def database_health_check(
    db: AsyncSession = Depends(get_db),
) -> dict[str, str] | JSONResponse:
    """Verify PostgreSQL connectivity via a lightweight SELECT 1 query."""
    try:
        await check_database_connection(db)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        logger.warning("Database health check failed (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "service": "ledger",
                "database": "unavailable",
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Unexpected database health check failure (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "service": "ledger",
                "database": "unavailable",
            },
        )

    return {
        "status": "healthy",
        "service": "ledger",
        "database": "connected",
    }
