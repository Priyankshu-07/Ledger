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
    ReconciliationDelivery,
    Vendor,
)
from app.models.enums import (
    DocumentType,
    JobStatus,
    MatchMethod,
    MatchStatus,
    POFulfilmentStatus,
    POInvoicingStatus,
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
        fulfilment_status=POFulfilmentStatus.PARTIALLY_DELIVERED,
        invoicing_status=POInvoicingStatus.PARTIALLY_INVOICED,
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
                damaged_quantity=Decimal("2.0000"),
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
        match_id=match.id,
        status=ReconciliationStatus.PENDING_REVIEW,
        is_financially_valid=True,
        discrepancy_count=0,
        total_variance_amount=Decimal("0.0000"),
    )
    db_session.add(rec)
    await db_session.flush()

    # Associate multiple partial delivery receipts with one reconciliation.
    db_session.add_all(
        [
            ReconciliationDelivery(reconciliation_id=rec.id, delivery_receipt_id=dr1.id),
            ReconciliationDelivery(reconciliation_id=rec.id, delivery_receipt_id=dr2.id),
        ]
    )
    job = Job(
        document_id=inv1_doc.id,
        job_type="PARSE_CSV",
        status=JobStatus.PENDING,
    )
    db_session.add(job)
    await db_session.flush()

    # Duplicate reconciliation-delivery link must fail.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                ReconciliationDelivery(reconciliation_id=rec.id, delivery_receipt_id=dr1.id)
            )
            await db_session.flush()

    fetched_rec = (
        await db_session.execute(
            select(Reconciliation)
            .where(Reconciliation.id == rec.id)
            .options(selectinload(Reconciliation.delivery_receipts))
        )
    ).scalar_one()
    assert len(fetched_rec.delivery_receipts) == 2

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
    assert fetched_po.fulfilment_status == POFulfilmentStatus.PARTIALLY_DELIVERED
    assert fetched_po.invoicing_status == POInvoicingStatus.PARTIALLY_INVOICED
    assert fetched_po.fx_rate == Decimal("83.45678912")
    assert fetched_po.items[0].unit_price == Decimal("50000.1234")
    assert isinstance(fetched_po.items[0].unit_price, Decimal)


async def test_normalized_uniqueness_and_sha256_format_constraints(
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

    # Same vendor issuing case/whitespace variant must fail functional unique index.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Invoice(
                    vendor_id=vendor_a.id,
                    invoice_number="  inv-001 ",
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

    # Same normalized uniqueness check on PO numbers.
    db_session.add(
        PurchaseOrder(
            vendor_id=vendor_a.id,
            po_number="PO  900",
            order_date=date(2027, 1, 1),
            subtotal=Decimal("100"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("100"),
            base_subtotal=Decimal("100"),
            base_tax_amount=Decimal("0"),
            base_total_amount=Decimal("100"),
        )
    )
    await db_session.flush()
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                PurchaseOrder(
                    vendor_id=vendor_a.id,
                    po_number="po 900",
                    order_date=date(2027, 1, 2),
                    subtotal=Decimal("100"),
                    tax_amount=Decimal("0"),
                    total_amount=Decimal("100"),
                    base_subtotal=Decimal("100"),
                    base_tax_amount=Decimal("0"),
                    base_total_amount=Decimal("100"),
                )
            )
            await db_session.flush()

    # Document SHA-256 must be unique and strictly 64-char lowercase hex.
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

    # Uppercase hex must fail ck_documents_file_hash_sha256_hex.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Document(
                    vendor_id=vendor_b.id,
                    document_type=DocumentType.INVOICE,
                    document_number="INV-UPPER",
                    original_filename="upper.csv",
                    storage_path=f"uploads/{uuid.uuid4()}.csv",
                    file_hash="A" * 64,
                    mime_type="text/csv",
                    file_size=64,
                )
            )
            await db_session.flush()


async def test_fx_unity_damaged_qty_reversed_match_and_approval_uniqueness(
    db_session: AsyncSession,
) -> None:
    vendor = await _create_vendor(db_session, "Constraints Vendor")

    # Same currency with fx_rate != 1 must fail.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                PurchaseOrder(
                    vendor_id=vendor.id,
                    po_number="PO-BAD-FX",
                    order_date=date(2027, 1, 1),
                    currency="INR",
                    base_currency="INR",
                    fx_rate=Decimal("83.50000000"),
                    subtotal=Decimal("100"),
                    tax_amount=Decimal("0"),
                    total_amount=Decimal("100"),
                    base_subtotal=Decimal("8350"),
                    base_tax_amount=Decimal("0"),
                    base_total_amount=Decimal("8350"),
                )
            )
            await db_session.flush()

    # damaged_quantity > received_quantity must fail.
    dr = DeliveryReceipt(
        vendor_id=vendor.id,
        delivery_number="DR-DMG",
        delivery_date=date(2027, 1, 1),
    )
    db_session.add(dr)
    await db_session.flush()
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                DeliveryItem(
                    delivery_receipt_id=dr.id,
                    line_number=1,
                    description="Damaged excess",
                    received_quantity=Decimal("10"),
                    damaged_quantity=Decimal("11"),
                )
            )
            await db_session.flush()

    # Reversed match pair (B, A) when (A, B) exists must fail uq_matches_canonical_pair.
    doc_a = await _create_document(
        db_session,
        vendor_id=vendor.id,
        doc_type=DocumentType.PURCHASE_ORDER,
        file_hash="a" * 64,
        doc_number="PO-M",
    )
    doc_b = await _create_document(
        db_session,
        vendor_id=vendor.id,
        doc_type=DocumentType.INVOICE,
        file_hash="b" * 64,
        doc_number="INV-M",
    )
    db_session.add(
        Match(
            source_document_id=doc_a.id,
            candidate_document_id=doc_b.id,
            match_method=MatchMethod.EXACT,
            confidence_score=Decimal("0.9500"),
        )
    )
    await db_session.flush()
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Match(
                    source_document_id=doc_b.id,
                    candidate_document_id=doc_a.id,
                    match_method=MatchMethod.FUZZY,
                    confidence_score=Decimal("0.8000"),
                )
            )
            await db_session.flush()

    # Invoice can have rejected + approved reconciliation, but NOT two APPROVED reconciliations.
    inv = Invoice(
        vendor_id=vendor.id,
        invoice_number="INV-APP",
        invoice_date=date(2027, 1, 1),
        subtotal=Decimal("100"),
        tax_amount=Decimal("0"),
        total_amount=Decimal("100"),
        base_subtotal=Decimal("100"),
        base_tax_amount=Decimal("0"),
        base_total_amount=Decimal("100"),
    )
    db_session.add(inv)
    await db_session.flush()

    db_session.add_all(
        [
            Reconciliation(invoice_id=inv.id, status=ReconciliationStatus.REJECTED, is_current=False),
            Reconciliation(
                invoice_id=inv.id,
                status=ReconciliationStatus.APPROVED,
                is_financially_valid=True,
                is_current=True,
            ),
        ]
    )
    await db_session.flush()

    # Second APPROVED reconciliation (even with is_current=False) must fail uq_reconciliations_approved_invoice.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Reconciliation(
                    invoice_id=inv.id,
                    status=ReconciliationStatus.APPROVED,
                    is_financially_valid=True,
                    is_current=False,
                )
            )
            await db_session.flush()

    # Second current reconciliation (even non-APPROVED) must fail uq_reconciliations_current_invoice.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Reconciliation(
                    invoice_id=inv.id,
                    status=ReconciliationStatus.PENDING_REVIEW,
                    is_current=True,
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

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(delete(Vendor).where(Vendor.id == vendor.id))
            await db_session.flush()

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


async def test_audit_log_blocks_update_delete_and_truncate(db_session: AsyncSession) -> None:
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

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(
                update(AuditLog).where(AuditLog.id == entry.id).values(action="TAMPERED")
            )

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(delete(AuditLog).where(AuditLog.id == entry.id))

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(text("TRUNCATE TABLE audit_logs"))

    row = (
        await db_session.execute(text("SELECT count(*) FROM audit_logs WHERE id = :id"), {"id": entry.id})
    ).scalar_one()
    assert row == 1
