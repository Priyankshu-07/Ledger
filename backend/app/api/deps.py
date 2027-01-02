"""FastAPI dependency injection providers."""

from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.storage.base import StorageBackend
from app.storage.local import LocalStorageBackend


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Provide a request-scoped async database session with clean teardown."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


def get_storage() -> StorageBackend:
    """Provide the configured storage backend (overridable in tests)."""
    settings = get_settings()
    return LocalStorageBackend(
        base_dir=settings.UPLOAD_DIR,
        temp_dir=settings.UPLOAD_TEMP_DIR,
    )
