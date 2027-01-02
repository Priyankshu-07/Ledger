from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_db, get_storage
from app.core.config import Settings, get_settings
from app.main import create_app
from app.matching.deterministic import upsert_exact_document_match
from app.models import (
    DeliveryItem,
    DeliveryReceipt,
    Document,
    Invoice,
    InvoiceItem,
    Job,
    Match,
    PurchaseOrder,
    PurchaseOrderItem,
    Reconciliation,
    ReconciliationDelivery,
    Vendor,
)
from app.models.enums import (
    DocumentType,
    InvoiceStatus,
    POFulfilmentStatus,
    POInvoicingStatus,
    ReconciliationStatus,
)
from app.storage.base import StagedFile, StorageBackend, StorageError, StoredFile
from app.storage.local import LocalStorageBackend


@pytest.fixture
async def db_connection():
    settings = get_settings()
    test_engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    async with test_engine.connect() as conn:
        trans = await conn.begin()
        try:
            yield conn
        finally:
            await trans.rollback()
    await test_engine.dispose()


@pytest.fixture
async def db_session(db_connection) -> AsyncGenerator[AsyncSession, None]:
    session = AsyncSession(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    try:
        yield session
    finally:
        await session.close()


@pytest.fixture
async def api_client(
    db_connection,
    db_session: AsyncSession,
    tmp_path: Path,
) -> AsyncGenerator[tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession], None]:
    app = create_app()
    storage = LocalStorageBackend(base_dir=tmp_path / "uploads")

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with AsyncSession(
            bind=db_connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        ) as req_session:
            try:
                yield req_session
            except Exception:
                await req_session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_storage] = lambda: storage

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, storage, db_session

    app.dependency_overrides.clear()


async def _seed_vendor(session: AsyncSession, name: str = "Dell India Pvt Ltd") -> Vendor:
    vendor = Vendor(vendor_name=name, default_currency="INR")
    session.add(vendor)
    await session.commit()
    return vendor


def _csv_file(filename: str, content: str, content_type: str = "text/csv") -> dict[str, tuple[str, bytes, str]]:
    return {"file": (filename, content.encode("utf-8"), content_type)}


async def test_upload_validation_errors_and_no_orphan_files(
    api_client: tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession],
    tmp_path: Path,
) -> None:
    client, storage, session = api_client
    vendor = await _seed_vendor(session)

    # Unsupported file extension
    resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("invoice.pdf", "not a csv", "application/pdf"),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert resp.status_code == 415
    assert resp.json()["error"] == "UNSUPPORTED_FILE_TYPE"

    # Empty file
    resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("empty.csv", ""),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "EMPTY_FILE"

    # Unknown vendor cleans up stored file
    valid_po = (
        "po_number,order_date,line_number,sku,description,ordered_quantity,unit_price\n"
        "PO-1,2027-01-01,1,LAP-1,Laptop,10,50000\n"
    )
    resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("po.csv", valid_po),
        data={"document_type": "PURCHASE_ORDER", "vendor_id": str(uuid.uuid4())},
    )
    assert resp.status_code == 404
    assert resp.json()["error"] == "VENDOR_NOT_FOUND"
    assert list((tmp_path / "uploads").rglob("*.csv")) == []


async def test_upload_oversized_file_rejected(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    app = create_app()
    storage = LocalStorageBackend(base_dir=tmp_path / "uploads")
    tiny_settings = Settings(_env_file=None, MAX_UPLOAD_SIZE_BYTES=32)

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_settings] = lambda: tiny_settings

    vendor = await _seed_vendor(db_session)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/uploads",
            files=_csv_file("big.csv", "a" * 100),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )

    assert resp.status_code == 413
    assert resp.json()["error"] == "FILE_TOO_LARGE"
    assert list((tmp_path / "uploads").rglob("*.csv")) == []


async def test_upload_filesystem_failure_and_db_failure_cleanup(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    vendor = await _seed_vendor(db_session)

    # 1. Filesystem failure
    class FailingStorage(StorageBackend):
        async def stage_stream(self, chunks, *, extension: str, max_bytes: int) -> StagedFile:
            raise StorageError("disk full")

        async def read_staged_bytes(self, staged: StagedFile) -> bytes:
            raise StorageError("disk full")

        async def commit_staged(self, staged: StagedFile) -> StoredFile:
            raise StorageError("disk full")

        def cleanup_staged(self, staged: StagedFile) -> None:
            pass

        def read_bytes(self, storage_key: str) -> bytes:
            raise StorageError("disk full")

        def delete(self, storage_key: str) -> None:
            pass

        def exists(self, storage_key: str) -> bool:
            return False

    app1 = create_app()

    async def override_db_ok() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app1.dependency_overrides[get_db] = override_db_ok
    app1.dependency_overrides[get_storage] = lambda: FailingStorage()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app1), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/uploads",
            files=_csv_file("po.csv", "po_number,order_date,line_number,description,ordered_quantity,unit_price\nPO-1,2027-01-01,1,Item,1,10\n"),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    assert resp.status_code == 500
    assert resp.json()["error"] == "STORAGE_FAILURE"

    # 2. Database failure after file commit must clean up stored file
    app2 = create_app()
    local_storage = LocalStorageBackend(base_dir=tmp_path / "uploads_db_fail")

    class FailingAfterVendorSession:
        def __init__(self, inner: AsyncSession) -> None:
            self._inner = inner

        async def execute(self, *args, **kwargs):
            return await self._inner.execute(*args, **kwargs)

        def add(self, obj) -> None:
            self._inner.add(obj)

        async def flush(self) -> None:
            raise OperationalError("INSERT INTO documents", {}, Exception("db down"))

        async def rollback(self) -> None:
            await self._inner.rollback()

    async def override_db_fail():
        yield FailingAfterVendorSession(db_session)

    app2.dependency_overrides[get_db] = override_db_fail
    app2.dependency_overrides[get_storage] = lambda: local_storage

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2), base_url="http://testserver"
    ) as client:
        resp2 = await client.post(
            "/api/v1/uploads",
            files=_csv_file("po.csv", "po_number,order_date,line_number,description,ordered_quantity,unit_price\nPO-1,2027-01-01,1,Item,1,10\n"),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    assert resp2.status_code == 500
    assert resp2.json()["error"] == "DATABASE_FAILURE"
    assert list((tmp_path / "uploads_db_fail").rglob("*.csv")) == []


async def test_concurrent_duplicate_upload_handled_by_db_uniqueness(tmp_path: Path) -> None:
    """Two simultaneous uploads of identical CSV must result in one 201 and one 409."""
    settings = get_settings()
    engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    storage = LocalStorageBackend(base_dir=tmp_path / "concurrent_uploads")

    async with session_factory() as setup_session:
        vendor = Vendor(vendor_name=f"Concurrent Vendor {uuid.uuid4().hex[:8]}", default_currency="INR")
        setup_session.add(vendor)
        await setup_session.commit()
        vendor_id = vendor.id

    app = create_app()

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_storage] = lambda: storage

    po_csv = (
        f"po_number,order_date,line_number,sku,description,ordered_quantity,unit_price\n"
        f"PO-CONC-{uuid.uuid4().hex[:6]},2027-01-01,1,SKU-1,Concurrent Item,10,100\n"
    )

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1, r2 = await asyncio.gather(
                client.post(
                    "/api/v1/uploads",
                    files=_csv_file("po.csv", po_csv),
                    data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor_id)},
                ),
                client.post(
                    "/api/v1/uploads",
                    files=_csv_file("po.csv", po_csv),
                    data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor_id)},
                ),
            )

        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [201, 409]
        # Exactly one committed file on disk (loser cleaned up its file).
        assert len(list((tmp_path / "concurrent_uploads").rglob("*.csv"))) == 1
    finally:
        # Clean up committed rows in reverse FK order so ledger stays empty.
        async with session_factory() as cleanup:
            po_ids = list(
                (await cleanup.execute(select(PurchaseOrder.id).where(PurchaseOrder.vendor_id == vendor_id))).scalars().all()
            )
            doc_ids = list(
                (await cleanup.execute(select(Document.id).where(Document.vendor_id == vendor_id))).scalars().all()
            )
            if po_ids:
                await cleanup.execute(delete(PurchaseOrderItem).where(PurchaseOrderItem.purchase_order_id.in_(po_ids)))
                await cleanup.execute(delete(PurchaseOrder).where(PurchaseOrder.id.in_(po_ids)))
            if doc_ids:
                await cleanup.execute(delete(Job).where(Job.document_id.in_(doc_ids)))
                await cleanup.execute(delete(Document).where(Document.id.in_(doc_ids)))
            await cleanup.execute(delete(Vendor).where(Vendor.id == vendor_id))
            await cleanup.commit()
        await engine.dispose()


async def test_e2e_exact_match_split_invoices_and_multiple_deliveries(
    api_client: tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession],
) -> None:
    client, _storage, session = api_client
    vendor = await _seed_vendor(session, "Precision Supplies")

    # 1. Upload PO for 100 monitors @ 10,000 + 18% GST
    po_csv = (
        "po_number,order_date,expected_delivery_date,line_number,sku,description,ordered_quantity,unit_price,tax_rate\n"
        "PO-SPLIT-1,2027-01-01,2027-01-20,1,MON-27,27in Monitor,100,10000.00,18\n"
    )
    po_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("..\\evil\\po.csv", po_csv),  # Path traversal stripped safely
        data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
    )
    assert po_resp.status_code == 201
    po_body = po_resp.json()
    assert po_body["original_filename"] == "po.csv"
    assert "storage_path" not in po_body

    # Verify document detail & status endpoints (no storage_path leaked)
    doc_detail = await client.get(f"/api/v1/documents/{po_body['document_id']}")
    assert doc_detail.status_code == 200
    assert "storage_path" not in doc_detail.json()

    doc_status = await client.get(f"/api/v1/documents/{po_body['document_id']}/status")
    assert doc_status.status_code == 200
    assert doc_status.json()["processing_status"] == "EXTRACTED"
    assert doc_status.json()["latest_job_status"] == "COMPLETED"

    # 2. Upload Delivery Receipt #1 (partial delivery: 40 units)
    dr1_csv = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity,damaged_quantity\n"
        "DR-S1,2027-01-03,PO-SPLIT-1,1,MON-27,27in Monitor,40,0\n"
    )
    dr1_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("dr1.csv", dr1_csv),
        data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
    )
    assert dr1_resp.status_code == 201

    # 3. Upload Split Invoice #1 for 40 units -> PARTIALLY_MATCHED (valid!)
    inv1_csv = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "INV-S1,2027-01-04,PO-SPLIT-1,1,MON-27,27in Monitor,40,10000.00,18\n"
    )
    inv1_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv1.csv", inv1_csv),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id), "as_of_date": "2027-01-04"},
    )
    assert inv1_resp.status_code == 201
    assert inv1_resp.json()["reconciliation_outcome"] == "PARTIALLY_MATCHED"

    # 4. Upload Delivery Receipt #2 (remaining 60 units)
    dr2_csv = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity,damaged_quantity\n"
        "DR-S2,2027-01-06,PO-SPLIT-1,1,MON-27,27in Monitor,60,0\n"
    )
    dr2_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("dr2.csv", dr2_csv),
        data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
    )
    assert dr2_resp.status_code == 201

    # 5. Upload Split Invoice #2 for remaining 60 units -> MATCHED with BOTH delivery receipts linked!
    inv2_csv = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "INV-S2,2027-01-07,PO-SPLIT-1,1,MON-27,27in Monitor,60,10000.00,18\n"
    )
    inv2_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv2.csv", inv2_csv),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id), "as_of_date": "2027-01-07"},
    )
    assert inv2_resp.status_code == 201
    inv2_body = inv2_resp.json()
    assert inv2_body["reconciliation_outcome"] == "MATCHED"
    assert inv2_body["discrepancy_count"] == 0

    rec_resp = await client.get(f"/api/v1/reconciliations/{inv2_body['reconciliation_id']}")
    assert rec_resp.status_code == 200
    rec_json = rec_resp.json()
    assert rec_json["status"] == ReconciliationStatus.MATCHED.value  # Never auto-APPROVED!
    assert rec_json["is_financially_valid"] is True
    assert len(rec_json["delivery_receipt_ids"]) == 2

    po_obj = (
        await session.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == "PO-SPLIT-1"))
    ).scalar_one()
    assert po_obj.fulfilment_status == POFulfilmentStatus.FULLY_DELIVERED
    assert po_obj.invoicing_status == POInvoicingStatus.FULLY_INVOICED


async def test_e2e_discrepancies_pending_shortage_overdelivery_unmatched_and_duplicates(
    api_client: tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession],
) -> None:
    client, _storage, session = api_client
    vendor = await _seed_vendor(session, "Dell India")

    # PO for 100 laptops @ 50,000, expected by 2027-01-10
    po_csv = (
        "po_number,order_date,expected_delivery_date,line_number,sku,description,ordered_quantity,unit_price,tax_rate\n"
        "PO-DELL-1,2027-01-01,2027-01-10,1,DELL-5440,Dell Latitude Laptop,100,50000.00,18\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_dell.csv", po_csv),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    # 1. Invoice uploaded BEFORE any delivery receipt -> PENDING (NOT confirmed shortage!)
    inv_early = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "INV-EARLY,2027-01-02,PO-DELL-1,1,DELL-5440,Dell Latitude Laptop,100,50000.00,18\n"
    )
    early_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_early.csv", inv_early),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id), "as_of_date": "2027-01-02"},
    )
    assert early_resp.status_code == 201
    assert early_resp.json()["reconciliation_outcome"] == "PENDING"
    disc_resp = await client.get(
        f"/api/v1/reconciliations/{early_resp.json()['reconciliation_id']}/discrepancies"
    )
    codes = {d["code"] for d in disc_resp.json()["discrepancies"]}
    assert "DELIVERY_PENDING" in codes
    assert "CONFIRMED_DELIVERY_SHORTAGE" not in codes

    # Duplicate exact file rejected with 409
    dup_file_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_early_copy.csv", inv_early),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert dup_file_resp.status_code == 409
    assert dup_file_resp.json()["error"] == "DUPLICATE_FILE"

    # Different file bytes with same normalized invoice number -> 409 DUPLICATE_INVOICE
    inv_early_dup_biz = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "  inv-early ,2027-01-03,PO-DELL-1,1,DELL-5440,Dell Latitude Laptop,100,50000.00,18\n"
    )
    dup_biz_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_early_biz_dup.csv", inv_early_dup_biz),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert dup_biz_resp.status_code == 409
    assert dup_biz_resp.json()["error"] == "DUPLICATE_INVOICE"

    # 2. Unmatched invoice (unknown PO reference)
    inv_unmatched = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "INV-NO-PO,2027-01-05,PO-DOES-NOT-EXIST,1,DELL-5440,Dell Latitude Laptop,10,50000.00,18\n"
    )
    unm_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_unmatched.csv", inv_unmatched),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert unm_resp.status_code == 201
    assert unm_resp.json()["reconciliation_outcome"] == "UNMATCHED"

    # 3. Price + Tax + Confirmed Shortage + Undelivered Billed Quantity on a fresh PO
    po2_csv = (
        "po_number,order_date,expected_delivery_date,line_number,sku,description,ordered_quantity,unit_price,tax_rate\n"
        "PO-DELL-2,2027-01-01,2027-01-10,1,DELL-5440,Dell Latitude Laptop,100,50000.00,18\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_dell_2.csv", po2_csv),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    dr_short = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity,damaged_quantity\n"
        "DR-SHORT-1,2027-01-09,PO-DELL-2,1,DELL-5440,Dell Latitude Laptop,90,0\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("dr_short.csv", dr_short),
            data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    # Invoice billed 100 @ 52,000 with wrong 28% tax on 2027-01-15 (past expected_delivery_date)
    inv_bad = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "INV-BAD-2,2027-01-15,PO-DELL-2,1,DELL-5440,Dell Latitude Laptop,100,52000.00,28\n"
    )
    bad_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_bad.csv", inv_bad),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id), "as_of_date": "2027-01-15"},
    )
    assert bad_resp.status_code == 201
    assert bad_resp.json()["reconciliation_outcome"] == "CONFIRMED_DISCREPANCY"

    rec_bad = (
        await client.get(f"/api/v1/reconciliations/{bad_resp.json()['reconciliation_id']}")
    ).json()
    bad_codes = {d["code"] for d in rec_bad["discrepancies"]}
    assert "PRICE_EXCEEDS_PO" in bad_codes
    assert "TAX_RATE_MISMATCH" in bad_codes
    assert "CONFIRMED_DELIVERY_SHORTAGE" in bad_codes
    assert "INVOICED_QTY_EXCEEDS_DELIVERED" in bad_codes
    assert rec_bad["comparison_details"]["price_overbilling"] == "200000.00"
    assert rec_bad["comparison_details"]["undelivered_billed_amount"] == "500000.00"
    assert any("52000.00" in d["explanation"] and "50000.00" in d["explanation"] for d in rec_bad["discrepancies"])

    # 4. Over-delivery scenario on a fresh PO
    po3_csv = (
        "po_number,order_date,line_number,sku,description,ordered_quantity,unit_price\n"
        "PO-OVER-1,2027-01-01,1,BOX-1,Shipping Box,50,100.00\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_over.csv", po3_csv),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    dr_over = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity\n"
        "DR-OVER-1,2027-01-02,PO-OVER-1,1,BOX-1,Shipping Box,60\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("dr_over.csv", dr_over),
            data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    inv_over_qty = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price\n"
        "INV-OVER-1,2027-01-03,PO-OVER-1,1,BOX-1,Shipping Box,55,100.00\n"
    )
    over_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_over.csv", inv_over_qty),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert over_resp.status_code == 201
    over_rec = (
        await client.get(f"/api/v1/reconciliations/{over_resp.json()['reconciliation_id']}")
    ).json()
    assert over_rec["outcome"] == "CONFIRMED_DISCREPANCY"
    assert any(d["code"] == "INVOICED_QTY_EXCEEDS_PO" for d in over_rec["discrepancies"])
    delivery_states = [
        v["state"] for v in over_rec["comparison_details"]["delivery_assessments"].values()
    ]
    assert delivery_states == ["OVER_DELIVERED"]

    # Confirm invoice was NEVER auto-approved and did NOT mark PO FULLY_INVOICED.
    inv_row = (
        await session.execute(select(Invoice).where(Invoice.invoice_number == "INV-OVER-1"))
    ).scalar_one()
    assert inv_row.status == InvoiceStatus.DISCREPANCY_DETECTED

    po3_row = (
        await session.execute(select(PurchaseOrder).where(PurchaseOrder.po_number == "PO-OVER-1"))
    ).scalar_one()
    assert po3_row.invoicing_status == POInvoicingStatus.NOT_INVOICED


async def test_case_insensitive_sku_and_delivery_before_po_and_duplicate_sku_ambiguity(
    api_client: tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession],
) -> None:
    client, _storage, session = api_client
    vendor = await _seed_vendor(session, "Out-Of-Order Vendor")

    # 1. Delivery uploaded BEFORE PO (case-varied SKU "dell-5440")
    dr_csv = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity,damaged_quantity\n"
        "DR-EARLY-1,2027-01-02,PO-LATE-1,1,dell-5440,Dell Latitude,10,0\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("dr_early.csv", dr_csv),
            data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    # 2. PO uploaded AFTER Delivery (uppercase SKU "DELL-5440") -> auto-links delivery!
    po_csv = (
        "po_number,order_date,line_number,sku,description,ordered_quantity,unit_price,tax_rate\n"
        "PO-LATE-1,2027-01-01,1,DELL-5440,Dell Latitude,10,50000.00,18\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_late.csv", po_csv),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    # 3. Invoice uploaded AFTER PO (mixed-case SKU "Dell-5440") -> clean 3-way MATCHED!
    inv_csv = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,tax_rate\n"
        "INV-CASE-1,2027-01-03,PO-LATE-1,1,Dell-5440,Dell Latitude,10,50000.00,18\n"
    )
    inv_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_case.csv", inv_csv),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert inv_resp.status_code == 201
    assert inv_resp.json()["reconciliation_outcome"] == "MATCHED"
    rec = (await client.get(f"/api/v1/reconciliations/{inv_resp.json()['reconciliation_id']}")).json()
    assert len(rec["delivery_receipt_ids"]) == 1

    # 4. Duplicate SKU on PO without explicit po_line_number -> AMBIGUOUS_PO_LINE_MATCH
    po_dup_sku = (
        "po_number,order_date,line_number,sku,description,ordered_quantity,unit_price\n"
        "PO-DUP-SKU,2027-01-01,1,CABLE-USB,USB Cable Batch 1,10,500.00\n"
        "PO-DUP-SKU,2027-01-01,2,CABLE-USB,USB Cable Batch 2,10,550.00\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_dup.csv", po_dup_sku),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    inv_ambig = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price\n"
        "INV-AMBIG-1,2027-01-02,PO-DUP-SKU,1,CABLE-USB,USB Cable Batch 2,10,550.00\n"
    )
    ambig_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_ambig.csv", inv_ambig),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert ambig_resp.status_code == 201
    ambig_rec = (
        await client.get(f"/api/v1/reconciliations/{ambig_resp.json()['reconciliation_id']}")
    ).json()
    assert any(d["code"] == "AMBIGUOUS_PO_LINE_MATCH" for d in ambig_rec["discrepancies"])


async def test_rerun_lifecycle_pending_unmatched_final_invoice_and_terminal_409(
    api_client: tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession],
) -> None:
    client, _storage, session = api_client
    vendor = await _seed_vendor(session, "Lifecycle Vendor")

    # Unknown invoice ID -> 404 with standardized error envelope
    not_found = await client.post(f"/api/v1/reconciliations/invoices/{uuid.uuid4()}")
    assert not_found.status_code == 404
    assert not_found.json()["error"] == "INVOICE_NOT_FOUND"

    # 1. Invoice uploaded BEFORE PO (is_final_invoice=true, 6 of 10 units) -> UNMATCHED
    inv_csv = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price,is_final_invoice\n"
        "INV-REC-1,2027-01-02,PO-REC-1,1,ITEM-X,Widget X,6,1000.00,true\n"
    )
    inv_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_rec.csv", inv_csv),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert inv_resp.status_code == 201
    inv_id = inv_resp.json()["business_entity_id"]
    first_rec_id = inv_resp.json()["reconciliation_id"]
    assert inv_resp.json()["reconciliation_outcome"] == "UNMATCHED"

    # 2. PO uploaded afterwards -> auto-links invoice and moves it to PENDING
    po_csv = (
        "po_number,order_date,line_number,sku,description,ordered_quantity,unit_price\n"
        "PO-REC-1,2027-01-01,1,ITEM-X,Widget X,10,1000.00\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_rec.csv", po_csv),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    list_curr = (await client.get(f"/api/v1/reconciliations?invoice_id={inv_id}&current_only=true")).json()
    assert len(list_curr) == 1
    assert list_curr[0]["outcome"] == "PENDING"
    assert list_curr[0]["id"] != first_rec_id

    # 3. Delivery uploaded -> auto-reevaluates PENDING invoice to PARTIALLY_MATCHED, preserving is_final_invoice!
    dr_csv = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity\n"
        "DR-REC-1,2027-01-03,PO-REC-1,1,ITEM-X,Widget X,6\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("dr_rec.csv", dr_csv),
            data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    # Manual rerun without query param still preserves persisted is_final_invoice=True!
    rerun = await client.post(f"/api/v1/reconciliations/invoices/{inv_id}")
    assert rerun.status_code == 201
    rerun_body = rerun.json()
    assert rerun_body["is_current"] is True
    assert rerun_body["is_financially_valid"] is True
    assert rerun_body["comparison_details"]["is_final_invoice"] is True
    assert rerun_body["comparison_details"]["quantity_underbilling"] == "4000.00"

    # Full history preserved (superseded chain intact)
    all_recs = (await client.get(f"/api/v1/reconciliations?invoice_id={inv_id}&current_only=false")).json()
    assert len(all_recs) >= 3
    assert sum(1 for r in all_recs if r["is_current"]) == 1
    assert all(r["superseded_by_id"] is not None for r in all_recs if not r["is_current"])

    # 4. Terminal invoice status (APPROVED) rejects rerun with 409 Conflict
    inv_row = (await session.execute(select(Invoice).where(Invoice.id == uuid.UUID(inv_id)))).scalar_one()
    inv_row.status = InvoiceStatus.APPROVED
    await session.commit()

    conflict = await client.post(f"/api/v1/reconciliations/invoices/{inv_id}")
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "RECONCILIATION_CONFLICT"


async def test_concurrent_reconciliation_reruns_and_match_upsert() -> None:
    """Two concurrent reruns and match upserts must succeed safely with exactly one current record."""
    settings = get_settings()
    engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as s:
        vendor = Vendor(vendor_name=f"ConcRec Vendor {uuid.uuid4().hex[:6]}", default_currency="INR")
        s.add(vendor)
        await s.flush()

        doc_po = Document(
            vendor_id=vendor.id,
            document_type=DocumentType.PURCHASE_ORDER,
            document_number="PO-CR",
            original_filename="po.csv",
            storage_path=f"test/{uuid.uuid4().hex}.csv",
            file_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            mime_type="text/csv",
            file_size=50,
        )
        doc_inv = Document(
            vendor_id=vendor.id,
            document_type=DocumentType.INVOICE,
            document_number="INV-CR",
            original_filename="inv.csv",
            storage_path=f"test/{uuid.uuid4().hex}.csv",
            file_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            mime_type="text/csv",
            file_size=50,
        )
        s.add_all([doc_po, doc_inv])
        await s.flush()

        po = PurchaseOrder(
            vendor_id=vendor.id,
            document_id=doc_po.id,
            po_number="PO-CR",
            order_date=date(2027, 1, 1),
            subtotal=Decimal("1000"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("1000"),
            base_subtotal=Decimal("1000"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("1000"),
            items=[
                PurchaseOrderItem(
                    line_number=1,
                    sku="CR-1",
                    description="Item",
                    ordered_quantity=Decimal("10"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("1000"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("1000"),
                )
            ],
        )
        inv = Invoice(
            vendor_id=vendor.id,
            document_id=doc_inv.id,
            invoice_number="INV-CR",
            po_number_ref="PO-CR",
            invoice_date=date(2027, 1, 2),
            subtotal=Decimal("1000"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("1000"),
            base_subtotal=Decimal("1000"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("1000"),
            items=[
                InvoiceItem(
                    line_number=1,
                    sku="CR-1",
                    description="Item",
                    invoiced_quantity=Decimal("10"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("1000"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("1000"),
                )
            ],
        )
        s.add_all([po, inv])
        await s.commit()
        vendor_id, po_id, inv_id, doc_po_id, doc_inv_id = (
            vendor.id,
            po.id,
            inv.id,
            doc_po.id,
            doc_inv.id,
        )

    app = create_app()

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as req_s:
            yield req_s

    app.dependency_overrides[get_db] = override_get_db

    try:
        # 1. Concurrent canonical match upserts in opposite directions return the exact same Match.
        async def _run_match(src: uuid.UUID, cand: uuid.UUID) -> uuid.UUID:
            async with session_factory() as ms:
                m = await upsert_exact_document_match(
                    ms,
                    source_document_id=src,
                    candidate_document_id=cand,
                    match_details={"test": True},
                )
                await ms.commit()
                return m.id

        m1, m2 = await asyncio.gather(
            _run_match(doc_inv_id, doc_po_id),
            _run_match(doc_po_id, doc_inv_id),
        )
        assert m1 == m2

        # 2. Concurrent reconciliation reruns on the same invoice both succeed cleanly with 1 current row.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r1, r2 = await asyncio.gather(
                client.post(f"/api/v1/reconciliations/invoices/{inv_id}"),
                client.post(f"/api/v1/reconciliations/invoices/{inv_id}"),
            )
        assert r1.status_code == 201
        assert r2.status_code == 201

        async with session_factory() as check_s:
            recs = list(
                (await check_s.execute(select(Reconciliation).where(Reconciliation.invoice_id == inv_id))).scalars().all()
            )
            assert len(recs) == 2
            assert sum(1 for r in recs if r.is_current) == 1
    finally:
        async with session_factory() as c:
            await c.execute(delete(ReconciliationDelivery))
            # Clear self-referencing superseded_by_id before deleting reconciliations
            recs = list(
                (await c.execute(select(Reconciliation).where(Reconciliation.invoice_id == inv_id))).scalars().all()
            )
            for r in recs:
                r.superseded_by_id = None
            await c.flush()
            await c.execute(delete(Reconciliation).where(Reconciliation.invoice_id == inv_id))
            await c.execute(delete(Match).where(Match.source_document_id.in_([doc_po_id, doc_inv_id])))
            await c.execute(delete(InvoiceItem).where(InvoiceItem.invoice_id == inv_id))
            await c.execute(delete(Invoice).where(Invoice.id == inv_id))
            await c.execute(delete(PurchaseOrderItem).where(PurchaseOrderItem.purchase_order_id == po_id))
            await c.execute(delete(PurchaseOrder).where(PurchaseOrder.id == po_id))
            await c.execute(delete(Document).where(Document.id.in_([doc_po_id, doc_inv_id])))
            await c.execute(delete(Vendor).where(Vendor.id == vendor_id))
            await c.commit()
        await engine.dispose()


async def test_deterministic_split_invoice_ordering_when_uploaded_before_po(
    api_client: tuple[httpx.AsyncClient, LocalStorageBackend, AsyncSession],
) -> None:
    """Split invoices uploaded out-of-date-order before their PO must reconcile by (invoice_date, created_at, id)."""
    client, _storage, session = api_client
    vendor = await _seed_vendor(session, "Ordered Split Vendor")

    # Upload delivery for 10 units before PO
    dr_csv = (
        "delivery_number,delivery_date,po_number_ref,line_number,sku,description,received_quantity\n"
        "DR-ORD-1,2027-01-01,PO-ORD-1,1,ORD-SKU,Ordered Item,10\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("dr_ord.csv", dr_csv),
            data={"document_type": "DELIVERY_RECEIPT", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    # Upload LATER-dated invoice FIRST (6 units)
    inv_later_csv = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price\n"
        "INV-ORD-LATER,2027-01-05,PO-ORD-1,1,ORD-SKU,Ordered Item,6,1000.00\n"
    )
    later_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_later.csv", inv_later_csv),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert later_resp.status_code == 201
    later_inv_id = later_resp.json()["business_entity_id"]

    # Upload EARLIER-dated invoice SECOND (6 units; together 12 > 10)
    inv_earlier_csv = (
        "invoice_number,invoice_date,po_number_ref,line_number,sku,description,invoiced_quantity,unit_price\n"
        "INV-ORD-EARLIER,2027-01-02,PO-ORD-1,1,ORD-SKU,Ordered Item,6,1000.00\n"
    )
    earlier_resp = await client.post(
        "/api/v1/uploads",
        files=_csv_file("inv_earlier.csv", inv_earlier_csv),
        data={"document_type": "INVOICE", "vendor_id": str(vendor.id)},
    )
    assert earlier_resp.status_code == 201
    earlier_inv_id = earlier_resp.json()["business_entity_id"]

    # Now upload the PO for 10 units -> earlier invoice_date must reconcile first and pass,
    # while later invoice_date reconciles second and catches the 2-unit over-invoicing.
    po_csv = (
        "po_number,order_date,line_number,sku,description,ordered_quantity,unit_price\n"
        "PO-ORD-1,2027-01-01,1,ORD-SKU,Ordered Item,10,1000.00\n"
    )
    assert (
        await client.post(
            "/api/v1/uploads",
            files=_csv_file("po_ord.csv", po_csv),
            data={"document_type": "PURCHASE_ORDER", "vendor_id": str(vendor.id)},
        )
    ).status_code == 201

    earlier_rec = (
        await client.get(f"/api/v1/reconciliations?invoice_id={earlier_inv_id}&current_only=true")
    ).json()[0]
    later_rec = (
        await client.get(f"/api/v1/reconciliations?invoice_id={later_inv_id}&current_only=true")
    ).json()[0]

    assert earlier_rec["is_financially_valid"] is True
    assert earlier_rec["outcome"] == "PARTIALLY_MATCHED"
    assert later_rec["is_financially_valid"] is False
    assert any(d["code"] == "INVOICED_QTY_EXCEEDS_PO" for d in later_rec["discrepancies"])


async def test_concurrent_po_upload_and_invoice_rerun_prevents_stale_unmatched() -> None:
    """A concurrent invoice rerun seeing po=None before PO commit must re-resolve PO after locking."""
    from app.services.reconciliation import link_unlinked_documents_for_po, reconcile_invoice

    settings = get_settings()
    engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as s:
        vendor = Vendor(vendor_name=f"Race Vendor {uuid.uuid4().hex[:6]}", default_currency="INR")
        s.add(vendor)
        await s.flush()

        inv = Invoice(
            vendor_id=vendor.id,
            invoice_number=f"INV-RACE-{uuid.uuid4().hex[:6]}",
            po_number_ref="PO-RACE-1",
            invoice_date=date(2027, 1, 2),
            subtotal=Decimal("1000"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("1000"),
            base_subtotal=Decimal("1000"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("1000"),
            items=[
                InvoiceItem(
                    line_number=1,
                    sku="RACE-1",
                    description="Race Item",
                    invoiced_quantity=Decimal("10"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("1000"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("1000"),
                )
            ],
        )
        s.add(inv)
        await s.flush()
        await reconcile_invoice(s, inv)  # Initial UNMATCHED reconciliation
        await s.commit()
        vendor_id, inv_id = vendor.id, inv.id

    po_id_holder: list[uuid.UUID] = []
    dr_id_holder: list[uuid.UUID] = []
    tx1_locked_invoice = asyncio.Event()

    async def tx1_upload_po_and_delivery() -> None:
        async with session_factory() as s1:
            po = PurchaseOrder(
                vendor_id=vendor_id,
                po_number="PO-RACE-1",
                order_date=date(2027, 1, 1),
                subtotal=Decimal("1000"),
                tax_amount=Decimal("0"),
                total_amount=Decimal("1000"),
                base_subtotal=Decimal("1000"),
                base_tax_amount=Decimal("0"),
                base_total_amount=Decimal("1000"),
                items=[
                    PurchaseOrderItem(
                        line_number=1,
                        sku="RACE-1",
                        description="Race Item",
                        ordered_quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                        tax_rate=Decimal("0"),
                        line_subtotal=Decimal("1000"),
                        tax_amount=Decimal("0"),
                        line_total=Decimal("1000"),
                    )
                ],
            )
            s1.add(po)
            await s1.flush()
            po_id_holder.append(po.id)

            dr = DeliveryReceipt(
                vendor_id=vendor_id,
                purchase_order_id=po.id,
                delivery_number=f"DR-RACE-{uuid.uuid4().hex[:6]}",
                po_number_ref="PO-RACE-1",
                delivery_date=date(2027, 1, 1),
                items=[
                    DeliveryItem(
                        purchase_order_item_id=po.items[0].id,
                        line_number=1,
                        sku="RACE-1",
                        description="Race Item",
                        received_quantity=Decimal("10"),
                    )
                ],
            )
            s1.add(dr)
            await s1.flush()
            dr_id_holder.append(dr.id)

            # Links invoice + acquires Invoice FOR UPDATE inside uncommitted tx1
            await link_unlinked_documents_for_po(s1, po)
            tx1_locked_invoice.set()
            # Hold lock briefly so tx2 starts, sees po=None, and blocks on Invoice FOR UPDATE
            await asyncio.sleep(0.15)
            await s1.commit()

    async def tx2_concurrent_rerun() -> None:
        await tx1_locked_invoice.wait()
        async with session_factory() as s2:
            inv_obj = (
                await s2.execute(select(Invoice).where(Invoice.id == inv_id))
            ).scalar_one()
            await reconcile_invoice(s2, inv_obj)
            await s2.commit()

    try:
        await asyncio.gather(tx1_upload_po_and_delivery(), tx2_concurrent_rerun())

        async with session_factory() as verify_s:
            current_rec = (
                await verify_s.execute(
                    select(Reconciliation).where(
                        Reconciliation.invoice_id == inv_id,
                        Reconciliation.is_current.is_(True),
                    )
                )
            ).scalar_one()
            # Stale UNMATCHED must NEVER supersede the valid MATCHED reconciliation!
            assert current_rec.purchase_order_id == po_id_holder[0]
            assert current_rec.is_financially_valid is True
            assert (current_rec.comparison_details or {}).get("outcome") == "MATCHED"
    finally:
        async with session_factory() as c:
            await c.execute(delete(ReconciliationDelivery))
            recs = list(
                (await c.execute(select(Reconciliation).where(Reconciliation.invoice_id == inv_id))).scalars().all()
            )
            for r in recs:
                r.superseded_by_id = None
            await c.flush()
            await c.execute(delete(Reconciliation).where(Reconciliation.invoice_id == inv_id))
            await c.execute(delete(InvoiceItem).where(InvoiceItem.invoice_id == inv_id))
            await c.execute(delete(Invoice).where(Invoice.id == inv_id))
            if dr_id_holder:
                await c.execute(delete(DeliveryItem).where(DeliveryItem.delivery_receipt_id.in_(dr_id_holder)))
                await c.execute(delete(DeliveryReceipt).where(DeliveryReceipt.id.in_(dr_id_holder)))
            if po_id_holder:
                await c.execute(delete(PurchaseOrderItem).where(PurchaseOrderItem.purchase_order_id.in_(po_id_holder)))
                await c.execute(delete(PurchaseOrder).where(PurchaseOrder.id.in_(po_id_holder)))
            await c.execute(delete(Vendor).where(Vendor.id == vendor_id))
            await c.commit()
        await engine.dispose()
