"""Unit tests for configuration and sensitive-data log redaction."""

from __future__ import annotations

import logging

from app.core.config import Settings
from app.core.logging import SensitiveDataFilter, redact_sensitive_text


def test_async_database_url_encodes_special_characters() -> None:
    settings = Settings(
        _env_file=None,
        POSTGRES_HOST="localhost",
        POSTGRES_PORT=5432,
        POSTGRES_DB="ledger",
        POSTGRES_USER="postgres",
        POSTGRES_PASSWORD="p@ss:w/rd%#1?=",
    )

    url = settings.async_database_url
    assert url.drivername == "postgresql+asyncpg"
    assert url.username == "postgres"
    assert url.host == "localhost"
    assert url.port == 5432
    assert url.database == "ledger"
    assert url.password == "p@ss:w/rd%#1?="
    assert "***" in url.render_as_string(hide_password=True)
    assert "p@ss" not in url.render_as_string(hide_password=True)

    encoded = url.render_as_string(hide_password=False)
    assert "p%40ss%3Aw%2Frd%25%231%3F%3D" in encoded


def test_cors_origins_parses_comma_separated_and_json() -> None:
    csv_settings = Settings(
        _env_file=None,
        CORS_ORIGINS="http://localhost:5173, http://127.0.0.1:5173",
    )
    assert csv_settings.CORS_ORIGINS == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    json_settings = Settings(
        _env_file=None,
        CORS_ORIGINS='["http://localhost:3000"]',
    )
    assert json_settings.CORS_ORIGINS == ["http://localhost:3000"]


def test_sensitive_data_redaction_masks_urls_and_passwords() -> None:
    raw = "Failed connecting to postgresql+asyncpg://postgres:s3cr3t!@localhost:5432/ledger password=my_secret"
    redacted = redact_sensitive_text(raw)
    assert "s3cr3t!" not in redacted
    assert "my_secret" not in redacted
    assert "postgresql+asyncpg://postgres:***@localhost:5432/ledger" in redacted
    assert "password=***" in redacted

    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="DSN: %s",
        args=("postgresql+asyncpg://postgres:topsecret@localhost:5432/ledger",),
        exc_info=None,
    )
    assert SensitiveDataFilter().filter(record) is True
    assert "topsecret" not in record.getMessage()
