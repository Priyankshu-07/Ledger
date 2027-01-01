from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.models import (
    AuditLog,
    CreditNote,
    CreditNoteItem,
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
    Vendor,
)
from app.models.enums import (
    DocumentType,
    JobStatus,
    MatchMethod,
    MatchStatus,
    ReconciliationStatus,
)


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Run each DB test inside a rolled-back transaction so ledger stays clean."""
    settings = get_settings()
    test_engine = create_async_engine(settings.async_database_url, poolclass=NullPool)
    async with test_engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(
            bind=conn,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await test_engine.dispose()


async def _create_vendor(session: AsyncSession, name: str, gst: str | None = None) -> Vendor:
    vendor = Vendor(vendor_name=name, gst_number=gst, default_currency="INR")
    session.add(vendor)
    await session.flush()
    return vendor


async def _create_document(
    session: AsyncSession,
    *,
    vendor_id: uuid.UUID | None,
    doc_type: DocumentType,
    file_hash: str,
    doc_number: str,
) -> Document:
    doc = Document(
        vendor_id=vendor_id,
        document_type=doc_type,
        document_number=doc_number,
        original_filename=f"{doc_number}.csv",
        storage_path=f"uploads/{uuid.uuid4()}.csv",
        file_hash=file_hash,
        mime_type="text/csv",
        file_size=128,
    )
    session.add(doc)
    await session.flush()
    return doc


async def test_full_relational_graph_partial_deliveries_split_invoices_and_precision(
    db_session: AsyncSession,
) -> None:
    vendor = await _create_vendor(db_session, "Acme Tech Pvt Ltd", "29ABCDE1234F1Z5")

    po_doc = await _create_document(
        db_session,
        vendor_id=vendor.id,
        doc_type=DocumentType.PURCHASE_ORDER,
        file_hash="1" * 64,
        doc_number="PO-100",
    )
    inv1_doc = await _create_document(
        db_session,
        vendor_id=vendor.id,
        doc_type=DocumentType.INVOICE,
        file_hash="2" * 64,
        doc_number="INV-101",
    )

    po = PurchaseOrder(
        vendor_id=vendor.id,
        document_id=po_doc.id,
        po_number="PO-100",
        order_date=date(2027, 1, 1),
        currency="USD",
        base_currency="INR",
        fx_rate=Decimal("83.45678912"),
        fx_rate_date=date(2027, 1, 1),
        fx_rate_source="RBI",
        subtotal=Decimal("1000.1234"),
        tax_amount=Decimal("0.0000"),
        total_amount=Decimal("1000.1234"),
        base_subtotal=Decimal("83467.0876"),
        base_tax_amount=Decimal("0.0000"),
        base_total_amount=Decimal("83467.0876"),
    )
    po_item = PurchaseOrderItem(
        purchase_order=po,
        line_number=1,
        sku="LAP-5440",
        description="Dell Latitude Laptop",
        ordered_quantity=Decimal("100.0000"),
        unit_price=Decimal("50000.1234"),
        tax_rate=Decimal("18.0000"),
        line_subtotal=Decimal("5000012.3400"),
        tax_amount=Decimal("900002.2212"),
        line_total=Decimal("5900014.5612"),
    )
    db_session.add(po)
    await db_session.flush()

    # Two partial delivery receipts for one PO
    dr1 = DeliveryReceipt(
        vendor_id=vendor.id,
        purchase_order_id=po.id,
        delivery_number="DR-1",
        delivery_date=date(2027, 1, 2),
        items=[
            DeliveryItem(
                purchase_order_item_id=po_item.id,
                line_number=1,
                sku="LAP-5440",
                description="Dell Latitude Laptop",
                received_quantity=Decimal("40.0000"),
            )
        ],
    )
    dr2 = DeliveryReceipt(
        vendor_id=vendor.id,
        purchase_order_id=po.id,
        delivery_number="DR-2",
        delivery_date=date(2027, 1, 3),
        items=[
            DeliveryItem(
                purchase_order_item_id=po_item.id,
                line_number=1,
                sku="LAP-5440",
                description="Dell Latitude Laptop",
                received_quantity=Decimal("50.0000"),
            )
        ],
    )
    db_session.add_all([dr1, dr2])

    # Two split invoices referencing the same PO
    inv1 = Invoice(
        vendor_id=vendor.id,
        purchase_order_id=po.id,
        document_id=inv1_doc.id,
        invoice_number="INV-101",
        po_number_ref="PO-100",
        invoice_date=date(2027, 1, 4),
        currency="USD",
        base_currency="INR",
        fx_rate=Decimal("83.45678912"),
        subtotal=Decimal("400.0000"),
        tax_amount=Decimal("0.0000"),
        total_amount=Decimal("400.0000"),
        base_subtotal=Decimal("33382.7156"),
        base_tax_amount=Decimal("0.0000"),
        base_total_amount=Decimal("33382.7156"),
        items=[
            InvoiceItem(
                purchase_order_item_id=po_item.id,
                line_number=1,
                sku="LAP-5440",
                description="Dell Latitude Laptop",
                invoiced_quantity=Decimal("40.0000"),
                unit_price=Decimal("50000.1234"),
                tax_rate=Decimal("18.0000"),
                line_subtotal=Decimal("2000004.9360"),
                tax_amount=Decimal("360000.8885"),
                line_total=Decimal("2360005.8245"),
            )
        ],
    )
    inv2 = Invoice(
        vendor_id=vendor.id,
        purchase_order_id=po.id,
        invoice_number="INV-102",
        po_number_ref="PO-100",
        invoice_date=date(2027, 1, 5),
        currency="USD",
        base_currency="INR",
        fx_rate=Decimal("83.45678912"),
        subtotal=Decimal("500.0000"),
        tax_amount=Decimal("0.0000"),
        total_amount=Decimal("500.0000"),
        base_subtotal=Decimal("41728.3946"),
        base_tax_amount=Decimal("0.0000"),
        base_total_amount=Decimal("41728.3946"),
    )
    db_session.add_all([inv1, inv2])
    await db_session.flush()

    cn = CreditNote(
        vendor_id=vendor.id,
        original_invoice_id=inv1.id,
        credit_note_number="CN-1",
        credit_note_date=date(2027, 1, 6),
        currency="USD",
        base_currency="INR",
        fx_rate=Decimal("83.45678912"),
        subtotal=Decimal("50.0000"),
        tax_adjustment=Decimal("9.0000"),
        total_credit_amount=Decimal("59.0000"),
        base_subtotal=Decimal("4172.8395"),
        base_tax_adjustment=Decimal("751.1111"),
        base_total_credit_amount=Decimal("4923.9506"),
        items=[
            CreditNoteItem(
                original_invoice_item_id=inv1.items[0].id,
                line_number=1,
                sku="LAP-5440",
                description="Price adjustment",
                adjusted_quantity=Decimal("1.0000"),
                unit_price_adjustment=Decimal("50.0000"),
                tax_rate=Decimal("18.0000"),
                line_subtotal=Decimal("50.0000"),
                tax_adjustment=Decimal("9.0000"),
                line_total=Decimal("59.0000"),
            )
        ],
    )
    match = Match(
        source_document_id=inv1_doc.id,
        candidate_document_id=po_doc.id,
        match_method=MatchMethod.EXACT,
        confidence_score=Decimal("1.0000"),
        match_status=MatchStatus.CONFIRMED,
        match_details={"po_number": "PO-100"},
    )
    db_session.add_all([cn, match])
    await db_session.flush()

    rec = Reconciliation(
        purchase_order_id=po.id,
        invoice_id=inv1.id,
        delivery_receipt_id=dr1.id,
        match_id=match.id,
        status=ReconciliationStatus.PENDING_REVIEW,
        is_financially_valid=True,
        discrepancy_count=0,
        total_variance_amount=Decimal("0.0000"),
    )
    job = Job(
        document_id=inv1_doc.id,
        job_type="PARSE_CSV",
        status=JobStatus.PENDING,
    )
    db_session.add_all([rec, job])
    await db_session.flush()

    fetched_po = (
        await db_session.execute(
            select(PurchaseOrder)
            .where(PurchaseOrder.id == po.id)
            .options(
                selectinload(PurchaseOrder.items),
                selectinload(PurchaseOrder.invoices),
                selectinload(PurchaseOrder.delivery_receipts),
            )
        )
    ).scalar_one()

    assert len(fetched_po.delivery_receipts) == 2
    assert len(fetched_po.invoices) == 2
    assert fetched_po.fx_rate == Decimal("83.45678912")
    assert fetched_po.items[0].unit_price == Decimal("50000.1234")
    assert isinstance(fetched_po.items[0].unit_price, Decimal)


async def test_vendor_scoped_invoice_uniqueness_and_document_hash_uniqueness(
    db_session: AsyncSession,
) -> None:
    vendor_a = await _create_vendor(db_session, "Vendor A")
    vendor_b = await _create_vendor(db_session, "Vendor B")

    # Different vendors can both issue INV-001.
    db_session.add_all(
        [
            Invoice(
                vendor_id=vendor_a.id,
                invoice_number="INV-001",
                invoice_date=date(2027, 1, 1),
                subtotal=Decimal("100"),
                tax_amount=Decimal("0"),
                total_amount=Decimal("100"),
                base_subtotal=Decimal("100"),
                base_tax_amount=Decimal("0"),
                base_total_amount=Decimal("100"),
            ),
            Invoice(
                vendor_id=vendor_b.id,
                invoice_number="INV-001",
                invoice_date=date(2027, 1, 1),
                subtotal=Decimal("200"),
                tax_amount=Decimal("0"),
                total_amount=Decimal("200"),
                base_subtotal=Decimal("200"),
                base_tax_amount=Decimal("0"),
                base_total_amount=Decimal("200"),
            ),
        ]
    )
    await db_session.flush()

    # Same vendor cannot issue duplicate INV-001.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Invoice(
                    vendor_id=vendor_a.id,
                    invoice_number="INV-001",
                    invoice_date=date(2027, 1, 2),
                    subtotal=Decimal("100"),
                    tax_amount=Decimal("0"),
                    total_amount=Decimal("100"),
                    base_subtotal=Decimal("100"),
                    base_tax_amount=Decimal("0"),
                    base_total_amount=Decimal("100"),
                )
            )
            await db_session.flush()

    # Raw document SHA-256 hash must be unique.
    shared_hash = "f" * 64
    await _create_document(
        db_session,
        vendor_id=vendor_a.id,
        doc_type=DocumentType.INVOICE,
        file_hash=shared_hash,
        doc_number="INV-001",
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Document(
                    vendor_id=vendor_b.id,
                    document_type=DocumentType.INVOICE,
                    document_number="INV-999",
                    original_filename="dup.csv",
                    storage_path=f"uploads/{uuid.uuid4()}.csv",
                    file_hash=shared_hash,
                    mime_type="text/csv",
                    file_size=64,
                )
            )
            await db_session.flush()


async def test_foreign_key_restrict_and_check_constraints(db_session: AsyncSession) -> None:
    vendor = await _create_vendor(db_session, "Protected Vendor")
    po = PurchaseOrder(
        vendor_id=vendor.id,
        po_number="PO-PROTECT",
        order_date=date(2027, 1, 1),
        subtotal=Decimal("100"),
        tax_amount=Decimal("0"),
        total_amount=Decimal("100"),
        base_subtotal=Decimal("100"),
        base_tax_amount=Decimal("0"),
        base_total_amount=Decimal("100"),
    )
    db_session.add(po)
    await db_session.flush()

    # RESTRICT prevents deleting a vendor referenced by a PO.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(delete(Vendor).where(Vendor.id == vendor.id))
            await db_session.flush()

    # Check constraints block negative financial amounts and invalid confidence scores.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                PurchaseOrder(
                    vendor_id=vendor.id,
                    po_number="PO-NEG",
                    order_date=date(2027, 1, 1),
                    subtotal=Decimal("-10"),
                    tax_amount=Decimal("0"),
                    total_amount=Decimal("-10"),
                    base_subtotal=Decimal("-10"),
                    base_tax_amount=Decimal("0"),
                    base_total_amount=Decimal("-10"),
                )
            )
            await db_session.flush()

    doc = await _create_document(
        db_session,
        vendor_id=vendor.id,
        doc_type=DocumentType.INVOICE,
        file_hash="c" * 64,
        doc_number="INV-SELF",
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Match(
                    source_document_id=doc.id,
                    candidate_document_id=doc.id,
                    match_method=MatchMethod.EXACT,
                    confidence_score=Decimal("1.0"),
                )
            )
            await db_session.flush()


async def test_audit_log_is_append_only_at_database_level(db_session: AsyncSession) -> None:
    entry = AuditLog(
        actor_id="user:finance-1",
        entity_type="reconciliation",
        entity_id=uuid.uuid4(),
        action="APPROVE",
        before_state={"status": "PENDING_REVIEW"},
        after_state={"status": "APPROVED"},
        reason="Matched PO and delivery receipt",
        audit_metadata={"ip": "127.0.0.1"},
    )
    db_session.add(entry)
    await db_session.flush()

    # UPDATE must be blocked by trg_audit_logs_append_only.
    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(
                update(AuditLog).where(AuditLog.id == entry.id).values(action="TAMPERED")
            )

    # DELETE must be blocked by trg_audit_logs_append_only.
    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(delete(AuditLog).where(AuditLog.id == entry.id))

    row = (await db_session.execute(text("SELECT count(*) FROM audit_logs WHERE id = :id"), {"id": entry.id})).scalar_one()
    assert row == 1
