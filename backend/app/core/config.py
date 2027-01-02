"""Application configuration powered by Pydantic Settings v2."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import URL, make_url

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
ENV_FILE = BACKEND_DIR / ".env"


class Settings(BaseSettings):
    """Centralised runtime settings loaded from environment and backend/.env."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application metadata & server behavior
    APP_NAME: str = "Ledger"
    APP_VERSION: str = "0.1.0"
    APP_ENV: Literal["development", "staging", "production", "test"] = "development"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    LOG_LEVEL: str = "INFO"

    # Explicit CORS allow-list (never unrestricted '*' by default)
    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
    )

    # PostgreSQL connection settings
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = Field(default=5432, ge=1, le=65535)
    POSTGRES_DB: str = "ledger"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: SecretStr = Field(default=SecretStr(""))
    DATABASE_URL: SecretStr | None = None

    # SQLAlchemy connection pool settings
    DB_POOL_SIZE: int = Field(default=5, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0)
    DB_POOL_TIMEOUT: int = Field(default=30, ge=1)
    DB_POOL_RECYCLE: int = Field(default=1800, ge=0)
    DB_ECHO: bool = False

    # Local filesystem upload storage settings
    UPLOAD_DIR: Path = Field(default_factory=lambda: REPO_ROOT / "data" / "uploads")
    UPLOAD_TEMP_DIR: Path | None = None
    MAX_UPLOAD_SIZE_BYTES: int = Field(default=10 * 1024 * 1024, ge=1)
    ALLOWED_UPLOAD_EXTENSIONS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [".csv"]
    )
    ALLOWED_UPLOAD_MIME_TYPES: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "text/csv",
            "application/csv",
            "application/vnd.ms-excel",
            "text/plain",
        ]
    )

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                if not isinstance(parsed, list):
                    raise ValueError("CORS_ORIGINS JSON value must be a list of origins")
                return [str(origin).strip() for origin in parsed if str(origin).strip()]
            return [origin.strip() for origin in raw.split(",") if origin.strip()]
        if isinstance(value, (list, tuple)):
            return [str(origin).strip() for origin in value if str(origin).strip()]
        raise ValueError("CORS_ORIGINS must be a list, JSON array, or comma-separated string")

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> str:
        return str(value).strip().upper() if value is not None else "INFO"

    @property
    def async_database_url(self) -> URL:
        """Build an asyncpg SQLAlchemy URL while safely encoding special characters."""
        if self.DATABASE_URL is not None:
            raw_url = self.DATABASE_URL.get_secret_value().strip()
            if raw_url:
                parsed = make_url(raw_url)
                if parsed.drivername in {"postgresql", "postgres"}:
                    parsed = parsed.set(drivername="postgresql+asyncpg")
                elif parsed.drivername != "postgresql+asyncpg":
                    raise ValueError(
                        "Unsupported database driver; expected PostgreSQL with asyncpg"
                    )
                return parsed

        password = self.POSTGRES_PASSWORD.get_secret_value()
        return URL.create(
            drivername="postgresql+asyncpg",
            username=self.POSTGRES_USER,
            password=password if password != "" else None,
            host=self.POSTGRES_HOST,
            port=self.POSTGRES_PORT,
            database=self.POSTGRES_DB,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
