from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

from app.extraction.csv_parser import CSVValidationError, parse_csv_document
from app.models.enums import DocumentType
from app.schemas.extraction import (
    ExtractedDeliveryReceipt,
    ExtractedInvoice,
    ExtractedPurchaseOrder,
)
from app.storage.base import EmptyFileError, FileTooLargeError, StorageError
from app.storage.local import LocalStorageBackend


async def _chunks(data: bytes, chunk_size: int = 16) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk_size):
        yield data[i : i + chunk_size]


def test_parse_valid_po_csv_with_fx_and_multiple_lines() -> None:
    csv_data = (
        "po_number,order_date,expected_delivery_date,currency,base_currency,fx_rate,line_number,sku,description,ordered_quantity,unit_price,tax_rate\n"
        "PO-2027-01,2027-01-01,2027-01-15,USD,INR,83.50,1,LAP-5440,Dell Latitude,10,600.00,18\n"
        "PO-2027-01,2027-01-01,2027-01-15,USD,INR,83.50,2,DOCK-1,USB-C Dock,10,100.00,18\n"
    ).encode("utf-8")

    parsed = parse_csv_document(csv_data, DocumentType.PURCHASE_ORDER)
    assert isinstance(parsed, ExtractedPurchaseOrder)
    assert parsed.po_number == "PO-2027-01"
    assert len(parsed.items) == 2
    assert parsed.subtotal == Decimal("7000.00")
    assert parsed.tax_amount == Decimal("1260.00")
    assert parsed.total_amount == Decimal("8260.00")
    assert parsed.base_total_amount == Decimal("689710.0000")


def test_parse_valid_invoice_csv() -> None:
    csv_data = (
        "invoice_number,invoice_date,po_number_ref,currency,line_number,sku,description,invoiced_quantity,unit_price,tax_rate,line_subtotal,tax_amount,line_total,subtotal,header_tax_amount,total_amount,is_final_invoice\n"
        "INV-001,2027-01-05,PO-2027-01,INR,1,LAP-5440,Dell Latitude,10,50000.00,18,500000.00,90000.00,590000.00,500000.00,90000.00,590000.00,true\n"
    ).encode("utf-8")

    parsed = parse_csv_document(csv_data, DocumentType.INVOICE)
    assert isinstance(parsed, ExtractedInvoice)
    assert parsed.invoice_number == "INV-001"
    assert parsed.po_number_ref == "PO-2027-01"
    assert parsed.is_final_invoice is True
    assert parsed.total_amount == Decimal("590000.00")


def test_parse_valid_delivery_csv() -> None:
    csv_data = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity,damaged_quantity\n"
        "DR-001,2027-01-03,PO-2027-01,1,LAP-5440,Dell Latitude,40,2\n"
    ).encode("utf-8")

    parsed = parse_csv_document(csv_data, DocumentType.DELIVERY_RECEIPT)
    assert isinstance(parsed, ExtractedDeliveryReceipt)
    assert parsed.delivery_number == "DR-001"
    assert parsed.items[0].received_quantity == Decimal("40.0000")
    assert parsed.items[0].damaged_quantity == Decimal("2.0000")


def test_parse_csv_rejects_missing_columns() -> None:
    csv_data = b"invoice_number,invoice_date,line_number\nINV-1,2027-01-01,1\n"
    with pytest.raises(CSVValidationError) as exc_info:
        parse_csv_document(csv_data, DocumentType.INVOICE)
    missing_fields = {e.field for e in exc_info.value.errors}
    assert {"description", "invoiced_quantity", "unit_price"}.issubset(missing_fields)


def test_parse_csv_rejects_invalid_numeric_monetary_and_inconsistent_totals() -> None:
    csv_data = (
        "invoice_number,invoice_date,line_number,description,invoiced_quantity,unit_price,tax_rate,line_total\n"
        "INV-1,2027-01-01,1,Item A,abc,100.00,18,118.00\n"
        "INV-1,2027-01-01,2,Item B,2,-50.00,18,100.00\n"
        "INV-1,2027-01-01,3,Item C,2,100.00,18,999.00\n"
    ).encode("utf-8")

    with pytest.raises(CSVValidationError) as exc_info:
        parse_csv_document(csv_data, DocumentType.INVOICE)
    assert len(exc_info.value.errors) >= 3
    assert any(e.row_number == 2 and e.field == "invoiced_quantity" for e in exc_info.value.errors)
    assert any(e.row_number == 4 and e.field == "line_total" for e in exc_info.value.errors)


def test_parse_csv_rejects_duplicate_line_numbers() -> None:
    csv_data = (
        "po_number,order_date,line_number,description,ordered_quantity,unit_price\n"
        "PO-1,2027-01-01,1,Item A,5,100\n"
        "PO-1,2027-01-01,1,Item B,5,200\n"
    ).encode("utf-8")

    with pytest.raises(CSVValidationError) as exc_info:
        parse_csv_document(csv_data, DocumentType.PURCHASE_ORDER)
    assert any(e.field == "line_number" and "Duplicate" in e.message for e in exc_info.value.errors)


def test_parse_csv_rejects_malformed_binary_and_header_only_files() -> None:
    # Binary NUL byte
    with pytest.raises(CSVValidationError, match="binary"):
        parse_csv_document(b"po_number\x00,order_date\n", DocumentType.PURCHASE_ORDER)

    # Header-only (no data rows)
    with pytest.raises(CSVValidationError, match="no data rows"):
        parse_csv_document(
            b"po_number,order_date,line_number,description,ordered_quantity,unit_price\n",
            DocumentType.PURCHASE_ORDER,
        )

    # Ragged extra column
    with pytest.raises(CSVValidationError, match="malformed rows"):
        parse_csv_document(
            b"po_number,order_date,line_number,description,ordered_quantity,unit_price\n"
            b"PO-1,2027-01-01,1,Item,1,100,EXTRA\n",
            DocumentType.PURCHASE_ORDER,
        )


async def test_local_storage_save_hash_limits_and_traversal_guards(tmp_path: Path) -> None:
    storage = LocalStorageBackend(base_dir=tmp_path / "uploads")
    payload = b"a,b\n1,2\n"

    stored = await storage.save_stream(_chunks(payload), extension=".csv", max_bytes=1024)
    assert stored.file_size == len(payload)
    assert stored.file_hash == hashlib.sha256(payload).hexdigest()
    assert storage.exists(stored.storage_key) is True
    assert storage.read_bytes(stored.storage_key) == payload

    # Empty file rejected without leaving temp files
    with pytest.raises(EmptyFileError):
        await storage.save_stream(_chunks(b""), extension=".csv", max_bytes=1024)

    # Oversized file rejected without leaving temp files
    with pytest.raises(FileTooLargeError):
        await storage.save_stream(_chunks(b"x" * 200), extension=".csv", max_bytes=100)
    assert list((tmp_path / "uploads" / ".tmp").glob("*.part")) == []

    # Path traversal rejected
    with pytest.raises(StorageError):
        storage.read_bytes("../secret.txt")

    storage.delete(stored.storage_key)
    assert storage.exists(stored.storage_key) is False

    # Staged file cleanup never touches final upload directory
    staged = await storage.stage_stream(_chunks(payload), extension=".csv", max_bytes=1024)
    assert await storage.read_staged_bytes(staged) == payload
    storage.cleanup_staged(staged)
    assert list((tmp_path / "uploads").rglob("*.csv")) == []


def test_parse_csv_rejects_conflicting_multirow_header_totals_and_dates() -> None:
    bad_inv = (
        "invoice_number,invoice_date,due_date,line_number,description,invoiced_quantity,unit_price,total_amount,is_final_invoice\n"
        "INV-1,2027-01-01,2027-01-30,1,Item A,1,100,200,true\n"
        "INV-1,2027-01-01,2027-02-15,2,Item B,1,100,999,false\n"
    ).encode("utf-8")

    with pytest.raises(CSVValidationError) as exc_info:
        parse_csv_document(bad_inv, DocumentType.INVOICE)
    bad_fields = {e.field for e in exc_info.value.errors}
    assert {"due_date", "total_amount", "is_final_invoice"}.issubset(bad_fields)

    bad_po = (
        "po_number,order_date,expected_delivery_date,line_number,description,ordered_quantity,unit_price,subtotal\n"
        "PO-1,2027-01-01,2027-01-10,1,Item A,1,100,200\n"
        "PO-1,2027-01-01,2027-01-20,2,Item B,1,100,300\n"
    ).encode("utf-8")

    with pytest.raises(CSVValidationError) as po_exc:
        parse_csv_document(bad_po, DocumentType.PURCHASE_ORDER)
    po_fields = {e.field for e in po_exc.value.errors}
    assert {"expected_delivery_date", "subtotal"}.issubset(po_fields)
