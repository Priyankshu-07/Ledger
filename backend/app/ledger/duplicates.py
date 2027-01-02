from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence, Set as AbstractSet
from dataclasses import dataclass

_WHITESPACE_RE = re.compile(r"\s+")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def normalize_doc_number(value: str) -> str:
    """Normalize document numbers identically to PostgreSQL functional unique indexes."""
    if not isinstance(value, str):
        raise TypeError("Document number must be a string")
    collapsed = _WHITESPACE_RE.sub(" ", value.strip())
    if not collapsed:
        raise ValueError("Document number cannot be blank")
    return collapsed.upper()


def normalize_sha256(file_hash: str) -> str:
    if not isinstance(file_hash, str):
        raise TypeError("file_hash must be a string")
    normalized = file_hash.strip().lower()
    if not _SHA256_HEX_RE.match(normalized):
        raise ValueError("file_hash must be a 64-character hexadecimal SHA-256 digest")
    return normalized


@dataclass(frozen=True, slots=True)
class VendorDocumentKey:
    vendor_id: str
    document_number: str

    def normalized(self) -> tuple[str, str]:
        return (str(self.vendor_id).strip(), normalize_doc_number(self.document_number))


def is_duplicate_invoice(
    vendor_id: str,
    invoice_number: str,
    existing_invoices: Sequence[VendorDocumentKey],
) -> bool:
    """Check vendor-scoped invoice uniqueness (same number across vendors is valid)."""
    target = VendorDocumentKey(vendor_id=vendor_id, document_number=invoice_number).normalized()
    return any(item.normalized() == target for item in existing_invoices)


def find_duplicate_vendor_documents(
    records: Sequence[VendorDocumentKey],
) -> list[tuple[str, str]]:
    """Return normalized (vendor_id, document_number) pairs that appear more than once."""
    counts = Counter(item.normalized() for item in records)
    return sorted(key for key, count in counts.items() if count > 1)


def is_duplicate_file_hash(file_hash: str, existing_hashes: AbstractSet[str]) -> bool:
    """Check SHA-256 raw file deduplication separately from business-level duplicates."""
    target = normalize_sha256(file_hash)
    return target in {normalize_sha256(h) for h in existing_hashes}
