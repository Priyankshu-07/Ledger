from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_db
from app.core.config import get_settings
from app.main import create_app
from app.models import (
    AuditLog,
    DeliveryItem,
    DeliveryReceipt,
    IdempotencyKey,
    Invoice,
    InvoiceItem,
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
    PurchaseOrderStatus,
    ReconciliationStatus,
)
from app.services.reconciliation import reconcile_invoice


async def _seed_reconciled_case(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    invoice_unit_price: Decimal = Decimal("1000"),
    po_unit_price: Decimal = Decimal("1000"),
) -> dict[str, uuid.UUID]:
    """Create a Vendor, PO, DeliveryReceipt, Invoice, and current Reconciliation."""
    async with session_factory() as s:
        vendor = Vendor(vendor_name=f"M3 Vendor {uuid.uuid4().hex[:6]}", default_currency="INR")
        s.add(vendor)
        await s.flush()

        po = PurchaseOrder(
            vendor_id=vendor.id,
            po_number=f"PO-M3-{uuid.uuid4().hex[:6]}",
            order_date=date(2027, 1, 1),
            fulfilment_status=POFulfilmentStatus.FULLY_DELIVERED,
            status=PurchaseOrderStatus.DELIVERED,
            subtotal=po_unit_price * 10,
            tax_amount=Decimal("0"),
            total_amount=po_unit_price * 10,
            base_subtotal=po_unit_price * 10,
            base_tax_amount=Decimal("0"),
            base_total_amount=po_unit_price * 10,
            items=[
                PurchaseOrderItem(
                    line_number=1,
                    sku="SKU-M3",
                    description="M3 Test Item",
                    ordered_quantity=Decimal("10"),
                    unit_price=po_unit_price,
                    tax_rate=Decimal("0"),
                    line_subtotal=po_unit_price * 10,
                    tax_amount=Decimal("0"),
                    line_total=po_unit_price * 10,
                )
            ],
        )
        s.add(po)
        await s.flush()

        dr = DeliveryReceipt(
            vendor_id=vendor.id,
            purchase_order_id=po.id,
            delivery_number=f"DR-M3-{uuid.uuid4().hex[:6]}",
            po_number_ref=po.po_number,
            delivery_date=date(2027, 1, 2),
            items=[
                DeliveryItem(
                    purchase_order_item_id=po.items[0].id,
                    line_number=1,
                    sku="SKU-M3",
                    description="M3 Test Item",
                    received_quantity=Decimal("10"),
                )
            ],
        )
        inv = Invoice(
            vendor_id=vendor.id,
            purchase_order_id=po.id,
            invoice_number=f"INV-M3-{uuid.uuid4().hex[:6]}",
            po_number_ref=po.po_number,
            invoice_date=date(2027, 1, 3),
            subtotal=invoice_unit_price * 10,
            tax_amount=Decimal("0"),
            total_amount=invoice_unit_price * 10,
            base_subtotal=invoice_unit_price * 10,
            base_tax_amount=Decimal("0"),
            base_total_amount=invoice_unit_price * 10,
            items=[
                InvoiceItem(
                    purchase_order_item_id=po.items[0].id,
                    line_number=1,
                    sku="SKU-M3",
                    description="M3 Test Item",
                    invoiced_quantity=Decimal("10"),
                    unit_price=invoice_unit_price,
                    tax_rate=Decimal("0"),
                    line_subtotal=invoice_unit_price * 10,
                    tax_amount=Decimal("0"),
                    line_total=invoice_unit_price * 10,
                )
            ],
        )
        s.add_all([dr, inv])
        await s.flush()

        rec = await reconcile_invoice(s, inv)
        await s.commit()
        return {
            "vendor_id": vendor.id,
            "po_id": po.id,
            "dr_id": dr.id,
            "invoice_id": inv.id,
            "rec_id": rec.id,
        }


async def _cleanup_case(
    session_factory: async_sessionmaker[AsyncSession],
    ids: dict[str, uuid.UUID],
) -> None:
    # Note: audit_logs is append-only (triggers block DELETE/TRUNCATE), so tests that insert
    # audit rows clean up all business tables; Wait—to keep ledger DB 100% clean, we should NOT
    # leave audit_logs rows behind! Let's check how test_models_db.py handled audit_logs:
    # it used an outer rolled-back transaction! For multi-connection concurrency tests, we can
    # either run against an isolated temp DB OR note that committed audit_logs cannot be deleted.
    # Running M3 integration tests against a dedicated isolated temp DB (like migration test) or
    # rolled-back transactions keeps the development `ledger` database completely spotless!
    async with session_factory() as c:
        await c.execute(delete(IdempotencyKey).where(IdempotencyKey.target_id == ids["rec_id"]))
        await c.execute(delete(ReconciliationDelivery))
        recs = list(
            (await c.execute(select(Reconciliation).where(Reconciliation.invoice_id == ids["invoice_id"]))).scalars().all()
        )
        for r in recs:
            r.superseded_by_id = None
        await c.flush()
        await c.execute(delete(Reconciliation).where(Reconciliation.invoice_id == ids["invoice_id"]))
        await c.execute(delete(InvoiceItem).where(InvoiceItem.invoice_id == ids["invoice_id"]))
        await c.execute(delete(Invoice).where(Invoice.id == ids["invoice_id"]))
        await c.execute(delete(DeliveryItem).where(DeliveryItem.delivery_receipt_id == ids["dr_id"]))
        await c.execute(delete(DeliveryReceipt).where(DeliveryReceipt.id == ids["dr_id"]))
        await c.execute(delete(PurchaseOrderItem).where(PurchaseOrderItem.purchase_order_id == ids["po_id"]))
        await c.execute(delete(PurchaseOrder).where(PurchaseOrder.id == ids["po_id"]))
        await c.execute(delete(Vendor).where(Vendor.id == ids["vendor_id"]))
        await c.commit()


@pytest.fixture
async def isolated_m3_env() -> AsyncGenerator[tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]], None]:
    """Provision an isolated temporary PostgreSQL DB at head so committed audit_logs stay isolated."""
    from tests.integration.test_migration_228096b3a576 import _run_alembic
    from sqlalchemy import text

    settings = get_settings()
    base_url = settings.async_database_url
    admin_url = base_url.set(database="postgres")
    temp_db_name = f"ledger_m3_test_{uuid.uuid4().hex[:8]}"
    temp_db_url = base_url.set(database=temp_db_name)

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with admin_engine.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{temp_db_name}"'))

    _run_alembic(["upgrade", "head"], temp_db_url.render_as_string(hide_password=False))

    test_engine = create_async_engine(temp_db_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    app = create_app()

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as s:
            try:
                yield s
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield client, session_factory
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()
        async with admin_engine.connect() as conn:
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": temp_db_name},
            )
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db_name}"'))
        await admin_engine.dispose()


async def test_pending_review_queue_approval_audit_and_idempotency(
    isolated_m3_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = isolated_m3_env
    ids = await _seed_reconciled_case(session_factory)
    rec_id = ids["rec_id"]

    # 1. Pending queue includes the MATCHED reconciliation
    pending = await client.get("/api/v1/reconciliations/pending")
    assert pending.status_code == 200
    assert [r["id"] for r in pending.json()] == [str(rec_id)]

    # 2. Missing Idempotency-Key -> 400
    no_key = await client.post(
        f"/api/v1/reconciliations/{rec_id}/approve",
        json={"reviewer": "alice", "reason": "Looks good"},
    )
    assert no_key.status_code == 400
    assert no_key.json()["error"] == "MISSING_IDEMPOTENCY_KEY"

    # 3. Approve with Idempotency-Key -> 200
    idem_key = f"approve-{uuid.uuid4().hex}"
    resp = await client.post(
        f"/api/v1/reconciliations/{rec_id}/approve",
        headers={"Idempotency-Key": idem_key},
        json={"reviewer": "alice", "reason": "3-way match verified"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["reconciliation_status"] == "APPROVED"
    assert body["invoice_status"] == "APPROVED"
    assert body["reviewed_by"] == "declared:alice"
    assert body["review_reason"] == "3-way match verified"

    # 4. Replay with same Idempotency-Key and payload returns identical response, no extra audit row
    replay = await client.post(
        f"/api/v1/reconciliations/{rec_id}/approve",
        headers={"Idempotency-Key": idem_key},
        json={"reviewer": "alice", "reason": "3-way match verified"},
    )
    assert replay.status_code == 200
    assert replay.json() == body

    # 5. Reuse same Idempotency-Key with different payload -> 409 IDEMPOTENCY_KEY_CONFLICT
    conflict_payload = await client.post(
        f"/api/v1/reconciliations/{rec_id}/approve",
        headers={"Idempotency-Key": idem_key},
        json={"reviewer": "bob", "reason": "Different reviewer"},
    )
    assert conflict_payload.status_code == 409
    assert conflict_payload.json()["error"] == "IDEMPOTENCY_KEY_CONFLICT"

    # 6. Different Idempotency-Key on already approved reconciliation -> 409
    already_final = await client.post(
        f"/api/v1/reconciliations/{rec_id}/approve",
        headers={"Idempotency-Key": f"approve-2-{uuid.uuid4().hex}"},
        json={"reviewer": "bob"},
    )
    assert already_final.status_code == 409
    assert already_final.json()["error"] == "RECONCILIATION_ALREADY_FINALIZED"

    # 7. Approved invoice blocks subsequent reconciliation rerun (409)
    rerun = await client.post(f"/api/v1/reconciliations/invoices/{ids['invoice_id']}")
    assert rerun.status_code == 409

    # 8. Pending queue is now empty; audit-logs endpoint shows exactly 1 event
    assert (await client.get("/api/v1/reconciliations/pending")).json() == []
    audits = (await client.get(f"/api/v1/audit-logs?entity_type=reconciliation&entity_id={rec_id}")).json()
    assert len(audits) == 1
    assert audits[0]["action"] == "APPROVE_RECONCILIATION"
    assert audits[0]["actor_id"] == "declared:alice"
    assert audits[0]["audit_metadata"]["auth_mode"] == "unauthenticated_m3"
    assert audits[0]["before_state"]["reconciliation_status"] == "MATCHED"
    assert audits[0]["after_state"]["reconciliation_status"] == "APPROVED"


async def test_discrepancy_override_rejection_po_revert_and_superseded_protection(
    isolated_m3_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = isolated_m3_env

    # Case A: Discrepancy invoice requires override_discrepancies=true + reason to approve
    disc_ids = await _seed_reconciled_case(
        session_factory,
        invoice_unit_price=Decimal("1200"),
        po_unit_price=Decimal("1000"),
    )
    disc_rec_id = disc_ids["rec_id"]

    blocked = await client.post(
        f"/api/v1/reconciliations/{disc_rec_id}/approve",
        headers={"Idempotency-Key": f"k1-{uuid.uuid4().hex}"},
        json={"reviewer": "alice", "override_discrepancies": False},
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "DISCREPANCY_OVERRIDE_REQUIRED"

    approved = await client.post(
        f"/api/v1/reconciliations/{disc_rec_id}/approve",
        headers={"Idempotency-Key": f"k2-{uuid.uuid4().hex}"},
        json={
            "reviewer": "alice",
            "reason": "Approved rush surcharge",
            "override_discrepancies": True,
        },
    )
    assert approved.status_code == 200
    async with session_factory() as s:
        po = (await s.execute(select(PurchaseOrder).where(PurchaseOrder.id == disc_ids["po_id"]))).scalar_one()
        assert po.invoicing_status == POInvoicingStatus.FULLY_INVOICED

    # Case B: Supersede a reconciliation via rerun, verify old cannot be approved, then reject current
    matched_ids = await _seed_reconciled_case(session_factory)
    old_rec_id = matched_ids["rec_id"]
    rerun = await client.post(f"/api/v1/reconciliations/invoices/{matched_ids['invoice_id']}")
    assert rerun.status_code == 201
    new_rec_id = uuid.UUID(rerun.json()["id"])
    assert new_rec_id != old_rec_id

    superseded_attempt = await client.post(
        f"/api/v1/reconciliations/{old_rec_id}/approve",
        headers={"Idempotency-Key": f"sup-{uuid.uuid4().hex}"},
        json={"reviewer": "alice"},
    )
    assert superseded_attempt.status_code == 409
    assert superseded_attempt.json()["error"] == "RECONCILIATION_SUPERSEDED"

    # Reject without valid reason -> 422
    bad_reject = await client.post(
        f"/api/v1/reconciliations/{new_rec_id}/reject",
        headers={"Idempotency-Key": f"rej-bad-{uuid.uuid4().hex}"},
        json={"reviewer": "alice", "reason": "   "},
    )
    assert bad_reject.status_code == 422

    # Valid rejection reverts PO invoicing_status from FULLY_INVOICED -> NOT_INVOICED
    good_reject = await client.post(
        f"/api/v1/reconciliations/{new_rec_id}/reject",
        headers={"Idempotency-Key": f"rej-ok-{uuid.uuid4().hex}"},
        json={"reviewer": "alice", "reason": "Duplicate vendor submission"},
    )
    assert good_reject.status_code == 200
    assert good_reject.json()["reconciliation_status"] == "REJECTED"
    assert good_reject.json()["invoice_status"] == "REJECTED"

    async with session_factory() as s:
        po2 = (await s.execute(select(PurchaseOrder).where(PurchaseOrder.id == matched_ids["po_id"]))).scalar_one()
        assert po2.invoicing_status == POInvoicingStatus.NOT_INVOICED


async def test_concurrent_approvals_rejections_and_atomic_rollback(
    isolated_m3_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = isolated_m3_env

    # 1. Simultaneous approve + approve with DIFFERENT keys -> one 200, one 409, 1 audit log
    ids1 = await _seed_reconciled_case(session_factory)
    r1, r2 = await asyncio.gather(
        client.post(
            f"/api/v1/reconciliations/{ids1['rec_id']}/approve",
            headers={"Idempotency-Key": f"c1-{uuid.uuid4().hex}"},
            json={"reviewer": "alice"},
        ),
        client.post(
            f"/api/v1/reconciliations/{ids1['rec_id']}/approve",
            headers={"Idempotency-Key": f"c2-{uuid.uuid4().hex}"},
            json={"reviewer": "bob"},
        ),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]
    audits1 = (await client.get(f"/api/v1/audit-logs?entity_id={ids1['rec_id']}")).json()
    assert len(audits1) == 1

    # 2. Simultaneous approve + approve with SAME key -> both 200, identical response, 1 audit log
    ids2 = await _seed_reconciled_case(session_factory)
    shared_key = f"same-{uuid.uuid4().hex}"
    s1, s2 = await asyncio.gather(
        client.post(
            f"/api/v1/reconciliations/{ids2['rec_id']}/approve",
            headers={"Idempotency-Key": shared_key},
            json={"reviewer": "alice"},
        ),
        client.post(
            f"/api/v1/reconciliations/{ids2['rec_id']}/approve",
            headers={"Idempotency-Key": shared_key},
            json={"reviewer": "alice"},
        ),
    )
    assert s1.status_code == 200
    assert s2.status_code == 200
    assert s1.json() == s2.json()
    audits2 = (await client.get(f"/api/v1/audit-logs?entity_id={ids2['rec_id']}")).json()
    assert len(audits2) == 1

    # 3. Simultaneous approve + reject -> one 200, one 409, 1 audit log
    ids3 = await _seed_reconciled_case(session_factory)
    ar1, ar2 = await asyncio.gather(
        client.post(
            f"/api/v1/reconciliations/{ids3['rec_id']}/approve",
            headers={"Idempotency-Key": f"ar1-{uuid.uuid4().hex}"},
            json={"reviewer": "alice"},
        ),
        client.post(
            f"/api/v1/reconciliations/{ids3['rec_id']}/reject",
            headers={"Idempotency-Key": f"ar2-{uuid.uuid4().hex}"},
            json={"reviewer": "bob", "reason": "Rejected concurrently"},
        ),
    )
    assert sorted([ar1.status_code, ar2.status_code]) == [200, 409]
    audits3 = (await client.get(f"/api/v1/audit-logs?entity_id={ids3['rec_id']}")).json()
    assert len(audits3) == 1

    # 4. Failure during audit insert rolls back reconciliation, invoice, and idempotency key
    ids4 = await _seed_reconciled_case(session_factory)
    fail_key = f"fail-{uuid.uuid4().hex}"
    with patch(
        "app.services.approval.record_audit_event",
        new=AsyncMock(side_effect=OperationalError("INSERT INTO audit_logs", {}, Exception("db fail"))),
    ):
        failed = await client.post(
            f"/api/v1/reconciliations/{ids4['rec_id']}/approve",
            headers={"Idempotency-Key": fail_key},
            json={"reviewer": "alice"},
        )
    assert failed.status_code == 500
    assert failed.json()["error"] == "DATABASE_FAILURE"

    async with session_factory() as s:
        rec = (await s.execute(select(Reconciliation).where(Reconciliation.id == ids4["rec_id"]))).scalar_one()
        inv = (await s.execute(select(Invoice).where(Invoice.id == ids4["invoice_id"]))).scalar_one()
        key_row = (
            await s.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == fail_key))
        ).scalar_one_or_none()
        assert rec.status == ReconciliationStatus.MATCHED
        assert inv.status == InvoiceStatus.MATCHED
        assert key_row is None


async def test_404_decisions_po_recalculation_and_pending_audit_pagination(
    isolated_m3_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = isolated_m3_env

    # 1. 404 on approving or rejecting a nonexistent reconciliation
    missing_id = uuid.uuid4()
    nf_approve = await client.post(
        f"/api/v1/reconciliations/{missing_id}/approve",
        headers={"Idempotency-Key": f"nf-a-{uuid.uuid4().hex}"},
        json={"reviewer": "alice"},
    )
    assert nf_approve.status_code == 404
    assert nf_approve.json()["error"] == "RECONCILIATION_NOT_FOUND"

    nf_reject = await client.post(
        f"/api/v1/reconciliations/{missing_id}/reject",
        headers={"Idempotency-Key": f"nf-r-{uuid.uuid4().hex}"},
        json={"reviewer": "alice", "reason": "Does not exist"},
    )
    assert nf_reject.status_code == 404
    assert nf_reject.json()["error"] == "RECONCILIATION_NOT_FOUND"

    # 2. Rejecting the only MATCHED invoice on a PARTIALLY_INVOICED PO with NOT_DELIVERED -> ISSUED
    async with session_factory() as s:
        vendor = Vendor(vendor_name=f"RevPO Vendor {uuid.uuid4().hex[:6]}", default_currency="INR")
        s.add(vendor)
        await s.flush()

        po_undeliv = PurchaseOrder(
            vendor_id=vendor.id,
            po_number=f"PO-REV-{uuid.uuid4().hex[:6]}",
            order_date=date(2027, 1, 1),
            fulfilment_status=POFulfilmentStatus.NOT_DELIVERED,
            invoicing_status=POInvoicingStatus.PARTIALLY_INVOICED,
            status=PurchaseOrderStatus.PARTIALLY_INVOICED,
            subtotal=Decimal("1000"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("1000"),
            base_subtotal=Decimal("1000"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("1000"),
            items=[
                PurchaseOrderItem(
                    line_number=1,
                    sku="REV-1",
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
        s.add(po_undeliv)
        await s.flush()

        inv_only = Invoice(
            vendor_id=vendor.id,
            purchase_order_id=po_undeliv.id,
            invoice_number=f"INV-REV-{uuid.uuid4().hex[:6]}",
            po_number_ref=po_undeliv.po_number,
            invoice_date=date(2027, 1, 2),
            status=InvoiceStatus.MATCHED,
            subtotal=Decimal("500"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("500"),
            base_subtotal=Decimal("500"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("500"),
            items=[
                InvoiceItem(
                    purchase_order_item_id=po_undeliv.items[0].id,
                    line_number=1,
                    sku="REV-1",
                    description="Item",
                    invoiced_quantity=Decimal("5"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("500"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("500"),
                )
            ],
        )
        s.add(inv_only)
        await s.flush()
        rec_only = Reconciliation(
            purchase_order_id=po_undeliv.id,
            invoice_id=inv_only.id,
            status=ReconciliationStatus.PENDING_REVIEW,
            is_financially_valid=True,
            is_current=True,
        )
        s.add(rec_only)
        await s.commit()
        po_undeliv_id, rec_only_id = po_undeliv.id, rec_only.id

    # Verify PENDING_REVIEW appears in /pending
    pending_list = (await client.get("/api/v1/reconciliations/pending")).json()
    assert any(r["id"] == str(rec_only_id) and r["status"] == "PENDING_REVIEW" for r in pending_list)

    rej_only = await client.post(
        f"/api/v1/reconciliations/{rec_only_id}/reject",
        headers={"Idempotency-Key": f"rej-only-{uuid.uuid4().hex}"},
        json={"reviewer": "alice", "reason": "No delivery received"},
    )
    assert rej_only.status_code == 200
    async with session_factory() as s:
        po_check = (await s.execute(select(PurchaseOrder).where(PurchaseOrder.id == po_undeliv_id))).scalar_one()
        assert po_check.invoicing_status == POInvoicingStatus.NOT_INVOICED
        assert po_check.status == PurchaseOrderStatus.ISSUED

    # 3. Rejecting 1 of 2 MATCHED split invoices reverts FULLY_INVOICED -> PARTIALLY_INVOICED
    async with session_factory() as s:
        vendor2 = Vendor(vendor_name=f"SplitPO Vendor {uuid.uuid4().hex[:6]}", default_currency="INR")
        s.add(vendor2)
        await s.flush()

        po_split = PurchaseOrder(
            vendor_id=vendor2.id,
            po_number=f"PO-SPL-{uuid.uuid4().hex[:6]}",
            order_date=date(2027, 1, 1),
            fulfilment_status=POFulfilmentStatus.FULLY_DELIVERED,
            status=PurchaseOrderStatus.DELIVERED,
            subtotal=Decimal("1000"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("1000"),
            base_subtotal=Decimal("1000"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("1000"),
            items=[
                PurchaseOrderItem(
                    line_number=1,
                    sku="SPL-1",
                    description="Split Item",
                    ordered_quantity=Decimal("10"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("1000"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("1000"),
                )
            ],
        )
        s.add(po_split)
        await s.flush()

        dr_split = DeliveryReceipt(
            vendor_id=vendor2.id,
            purchase_order_id=po_split.id,
            delivery_number=f"DR-SPL-{uuid.uuid4().hex[:6]}",
            po_number_ref=po_split.po_number,
            delivery_date=date(2027, 1, 1),
            items=[
                DeliveryItem(
                    purchase_order_item_id=po_split.items[0].id,
                    line_number=1,
                    sku="SPL-1",
                    description="Split Item",
                    received_quantity=Decimal("10"),
                )
            ],
        )
        s.add(dr_split)
        await s.flush()

        inv_a = Invoice(
            vendor_id=vendor2.id,
            purchase_order_id=po_split.id,
            invoice_number=f"INV-A-{uuid.uuid4().hex[:6]}",
            po_number_ref=po_split.po_number,
            invoice_date=date(2027, 1, 2),
            subtotal=Decimal("400"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("400"),
            base_subtotal=Decimal("400"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("400"),
            items=[
                InvoiceItem(
                    purchase_order_item_id=po_split.items[0].id,
                    line_number=1,
                    sku="SPL-1",
                    description="Split Item",
                    invoiced_quantity=Decimal("4"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("400"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("400"),
                )
            ],
        )
        inv_b = Invoice(
            vendor_id=vendor2.id,
            purchase_order_id=po_split.id,
            invoice_number=f"INV-B-{uuid.uuid4().hex[:6]}",
            po_number_ref=po_split.po_number,
            invoice_date=date(2027, 1, 3),
            subtotal=Decimal("600"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("600"),
            base_subtotal=Decimal("600"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("600"),
            items=[
                InvoiceItem(
                    purchase_order_item_id=po_split.items[0].id,
                    line_number=1,
                    sku="SPL-1",
                    description="Split Item",
                    invoiced_quantity=Decimal("6"),
                    unit_price=Decimal("100"),
                    tax_rate=Decimal("0"),
                    line_subtotal=Decimal("600"),
                    tax_amount=Decimal("0"),
                    line_total=Decimal("600"),
                )
            ],
        )
        s.add_all([inv_a, inv_b])
        await s.flush()
        rec_a = await reconcile_invoice(s, inv_a)
        rec_b = await reconcile_invoice(s, inv_b)
        await s.commit()
        po_split_id, rec_a_id, rec_b_id = po_split.id, rec_a.id, rec_b.id

    # Pending pagination checks
    p_page1 = (await client.get("/api/v1/reconciliations/pending?limit=1&offset=0")).json()
    p_page2 = (await client.get("/api/v1/reconciliations/pending?limit=1&offset=1")).json()
    assert len(p_page1) == 1
    assert len(p_page2) == 1
    assert p_page1[0]["id"] != p_page2[0]["id"]

    # Approve rec_a, reject rec_b -> PO reverts FULLY_INVOICED -> PARTIALLY_INVOICED
    assert (
        await client.post(
            f"/api/v1/reconciliations/{rec_a_id}/approve",
            headers={"Idempotency-Key": f"app-a-{uuid.uuid4().hex}"},
            json={"reviewer": "alice"},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/reconciliations/{rec_b_id}/reject",
            headers={"Idempotency-Key": f"rej-b-{uuid.uuid4().hex}"},
            json={"reviewer": "alice", "reason": "Incorrect batch"},
        )
    ).status_code == 200

    async with session_factory() as s:
        po_s = (await s.execute(select(PurchaseOrder).where(PurchaseOrder.id == po_split_id))).scalar_one()
        assert po_s.invoicing_status == POInvoicingStatus.PARTIALLY_INVOICED
        assert po_s.status == PurchaseOrderStatus.PARTIALLY_INVOICED

    # 4. Audit-logs action filtering and pagination
    all_audits = (await client.get("/api/v1/audit-logs?limit=10&offset=0")).json()
    assert len(all_audits) == 3
    rej_audits = (await client.get("/api/v1/audit-logs?action=REJECT_RECONCILIATION")).json()
    assert len(rej_audits) == 2
    assert all(a["action"] == "REJECT_RECONCILIATION" for a in rej_audits)

    a_page1 = (await client.get("/api/v1/audit-logs?limit=1&offset=0")).json()
    a_page2 = (await client.get("/api/v1/audit-logs?limit=1&offset=1")).json()
    assert len(a_page1) == 1
    assert len(a_page2) == 1
    assert a_page1[0]["id"] != a_page2[0]["id"]
