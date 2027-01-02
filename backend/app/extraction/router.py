from __future__ import annotations

from app.extraction.csv_parser import CSVValidationError, parse_csv_document
from app.models.enums import DocumentType
from app.schemas.extraction import ExtractedDocument


class UnsupportedFormatError(ValueError):
    """Raised when an uploaded file format is not supported by the extraction router."""


def extract_document(
    raw_bytes: bytes,
    *,
    extension: str,
    document_type: DocumentType,
) -> ExtractedDocument:
    """Route raw file bytes to the appropriate parser (CSV only in M2)."""
    ext = extension.strip().lower()
    if ext == ".csv":
        return parse_csv_document(raw_bytes, document_type)
    raise UnsupportedFormatError(f"File extension {ext!r} is not supported; only .csv is enabled")


__all__ = ["CSVValidationError", "UnsupportedFormatError", "extract_document"]
