"""Centralised logging configuration with secret redaction."""

from __future__ import annotations

import logging
import logging.config
import re

_URL_CREDENTIAL_PATTERN = re.compile(r"([a-zA-Z0-9+._-]+://[^:\s/@]+:)([^@\s]+)(@)")
_KV_SECRET_PATTERN = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api_key)\b(\s*[=:]\s*)([^\s,;'\"]+)"
)


def redact_sensitive_text(text: str) -> str:
    """Mask URL passwords and common credential key-value pairs in log text."""
    masked = _URL_CREDENTIAL_PATTERN.sub(r"\1***\3", text)
    return _KV_SECRET_PATTERN.sub(r"\1\2***", masked)


class SensitiveDataFilter(logging.Filter):
    """Logging filter that prevents accidental leakage of credentials."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Format once using existing args if needed, then clear args to avoid re-formatting
        if record.args:
            try:
                rendered = record.getMessage()
            except Exception:
                rendered = str(record.msg)
            record.msg = redact_sensitive_text(rendered)
            record.args = ()
        elif isinstance(record.msg, str):
            record.msg = redact_sensitive_text(record.msg)
        return True


def configure_logging(log_level: str = "INFO") -> None:
    """Configure application, server, and database loggers consistently."""
    level_name = log_level.upper() if isinstance(log_level, str) else "INFO"
    if level_name not in logging.getLevelNamesMapping():
        level_name = "INFO"

    logging_config = {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "sensitive_data": {
                "()": SensitiveDataFilter,
            },
        },
        "formatters": {
            "standard": {
                "format": "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
                "datefmt": "%Y-%m-%dT%H:%M:%S%z",
            },
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "level": level_name,
                "formatter": "standard",
                "filters": ["sensitive_data"],
                "stream": "ext://sys.stdout",
            },
        },
        "root": {
            "level": level_name,
            "handlers": ["console"],
        },
        "loggers": {
            "app": {
                "level": level_name,
                "handlers": ["console"],
                "propagate": False,
            },
            "uvicorn": {
                "level": level_name,
                "handlers": ["console"],
                "propagate": False,
            },
            "uvicorn.error": {
                "level": level_name,
                "handlers": ["console"],
                "propagate": False,
            },
            "uvicorn.access": {
                "level": level_name,
                "handlers": ["console"],
                "propagate": False,
            },
            "sqlalchemy.engine": {
                "level": "WARNING",
                "handlers": ["console"],
                "propagate": False,
            },
            "alembic": {
                "level": level_name,
                "handlers": ["console"],
                "propagate": False,
            },
        },
    }

    logging.config.dictConfig(logging_config)
