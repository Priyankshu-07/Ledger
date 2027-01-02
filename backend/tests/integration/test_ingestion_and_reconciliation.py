from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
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
    InvoiceStatus,
    POFulfilmentStatus,
    POInvoicingStatus,
    ReconciliationStatus,
)
from app.storage.base import StorageBackend, StorageError, StoredFile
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
        async def save_stream(self, chunks, *, extension: str, max_bytes: int) -> StoredFile:
            raise StorageError("disk full")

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

    class FailingSession:
        async def execute(self, *args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("db down"))

        async def rollback(self) -> None:
            pass

    async def override_db_fail():
        yield FailingSession()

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

    # Confirm invoice was NEVER auto-approved.
    inv_row = (
        await session.execute(select(Invoice).where(Invoice.invoice_number == "INV-OVER-1"))
    ).scalar_one()
    assert inv_row.status == InvoiceStatus.DISCREPANCY_DETECTED
