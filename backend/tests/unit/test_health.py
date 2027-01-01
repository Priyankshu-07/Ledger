"""Unit tests for M0 application startup, routes, and health endpoints."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.api.deps import get_db
from app.main import create_app


@pytest.fixture
def test_app():
    application = create_app()
    yield application
    application.dependency_overrides.clear()


async def test_health_endpoint_returns_healthy(test_app) -> None:
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "healthy",
        "service": "ledger",
    }


async def test_database_health_endpoint_returns_200_when_db_available(test_app) -> None:
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=1)

    async def override_get_db() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    test_app.dependency_overrides[get_db] = override_get_db

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/v1/health/db")

    assert response.status_code == 200
    assert response.json() == {
        "status": "healthy",
        "service": "ledger",
        "database": "connected",
    }
    mock_session.execute.assert_awaited_once()
    executed_query = str(mock_session.execute.await_args.args[0])
    assert executed_query.strip().upper() == "SELECT 1"


async def test_database_health_endpoint_returns_503_without_leaking_secrets(test_app) -> None:
    mock_session = AsyncMock()
    sensitive_error = OperationalError(
        "SELECT 1",
        {},
        Exception("password authentication failed for postgresql+asyncpg://postgres:secret123@localhost:5432/ledger"),
    )
    mock_session.execute = AsyncMock(side_effect=sensitive_error)

    async def override_get_db() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    test_app.dependency_overrides[get_db] = override_get_db

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/v1/health/db")

    assert response.status_code == 503
    payload = response.json()
    assert payload == {
        "status": "unhealthy",
        "service": "ledger",
        "database": "unavailable",
    }
    body_text = response.text
    assert "secret123" not in body_text
    assert "postgresql+asyncpg" not in body_text
    assert "localhost" not in body_text


async def test_app_lifespan_routes_docs_and_cors(test_app) -> None:
    registered_paths = {
        path for route in test_app.routes if (path := getattr(route, "path", None))
    }
    openapi_paths = set(test_app.openapi().get("paths", {}).keys())

    assert "/api/v1/health" in openapi_paths
    assert "/api/v1/health/db" in openapi_paths
    assert "/docs" in registered_paths
    assert "/openapi.json" in registered_paths

    with patch("app.main.dispose_engine", new_callable=AsyncMock) as mock_dispose:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                docs_resp = await client.get("/docs")
                openapi_resp = await client.get("/openapi.json")
                allowed_cors = await client.get(
                    "/api/v1/health",
                    headers={"Origin": "http://localhost:5173"},
                )
                disallowed_cors = await client.get(
                    "/api/v1/health",
                    headers={"Origin": "https://evil.example.com"},
                )

        mock_dispose.assert_awaited_once()

    assert docs_resp.status_code == 200
    assert openapi_resp.status_code == 200
    assert allowed_cors.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert disallowed_cors.headers.get("access-control-allow-origin") is None
