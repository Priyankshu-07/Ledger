"""Async SQLAlchemy 2.0 engine, session factory, and declarative base."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings


class Base(DeclarativeBase):
    """Declarative base for future M1+ SQLAlchemy ORM models."""


settings = get_settings()

engine: AsyncEngine = create_async_engine(
    settings.async_database_url,
    pool_pre_ping=True,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_recycle=settings.DB_POOL_RECYCLE,
    echo=settings.DB_ECHO,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def check_database_connection(session: AsyncSession) -> None:
    """Verify PostgreSQL connectivity using a lightweight read-only query."""
    await session.execute(text("SELECT 1"))


async def dispose_engine() -> None:
    """Dispose of the SQLAlchemy async engine connection pool."""
    await engine.dispose()
