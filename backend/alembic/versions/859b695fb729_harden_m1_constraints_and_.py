"""harden_m1_constraints_and_reconciliation_deliveries

Revision ID: 859b695fb729
Revises: a97d7e8ed7a1
Create Date: 2027-01-02 13:52:44.212719

"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '859b695fb729'
down_revision: str | Sequence[str] | None = 'a97d7e8ed7a1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

po_fulfilment_status_enum = postgresql.ENUM(
    'NOT_DELIVERED',
    'PARTIALLY_DELIVERED',
    'FULLY_DELIVERED',
    'SHORT_CLOSED',
    name='po_fulfilment_status_enum',
    create_type=False,
)
po_invoicing_status_enum = postgresql.ENUM(
    'NOT_INVOICED',
    'PARTIALLY_INVOICED',
    'FULLY_INVOICED',
    name='po_invoicing_status_enum',
    create_type=False,
)


def upgrade() -> None:
    """Upgrade schema with M1 hardening constraints, triggers, and multi-delivery links."""
    bind = op.get_bind()
    po_fulfilment_status_enum.create(bind, checkfirst=True)
    po_invoicing_status_enum.create(bind, checkfirst=True)

    op.create_table(
        'reconciliation_deliveries',
        sa.Column('reconciliation_id', sa.UUID(), nullable=False),
        sa.Column('delivery_receipt_id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.ForeignKeyConstraint(
            ['delivery_receipt_id'],
            ['delivery_receipts.id'],
            name=op.f('fk_reconciliation_deliveries_delivery_receipt_id_delivery_receipts'),
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['reconciliation_id'],
            ['reconciliations.id'],
            name=op.f('fk_reconciliation_deliveries_reconciliation_id_reconciliations'),
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_reconciliation_deliveries')),
        sa.UniqueConstraint('reconciliation_id', 'delivery_receipt_id', name='uq_reconciliation_deliveries_pair'),
    )
    op.create_index(
        op.f('ix_reconciliation_deliveries_delivery_receipt_id'),
        'reconciliation_deliveries',
        ['delivery_receipt_id'],
        unique=False,
    )
    op.create_index(
        op.f('ix_reconciliation_deliveries_reconciliation_id'),
        'reconciliation_deliveries',
        ['reconciliation_id'],
        unique=False,
    )

    # Preserve any existing single-delivery links in the new association table.
    op.execute(
        """
        INSERT INTO reconciliation_deliveries (reconciliation_id, delivery_receipt_id)
        SELECT id, delivery_receipt_id
        FROM reconciliations
        WHERE delivery_receipt_id IS NOT NULL
        ON CONFLICT (reconciliation_id, delivery_receipt_id) DO NOTHING;
        """
    )

    # Separate PO fulfilment and invoicing tracks.
    op.add_column(
        'purchase_orders',
        sa.Column(
            'fulfilment_status',
            po_fulfilment_status_enum,
            server_default='NOT_DELIVERED',
            nullable=False,
        ),
    )
    op.add_column(
        'purchase_orders',
        sa.Column(
            'invoicing_status',
            po_invoicing_status_enum,
            server_default='NOT_INVOICED',
            nullable=False,
        ),
    )
    op.create_index(
        op.f('ix_purchase_orders_fulfilment_status'),
        'purchase_orders',
        ['fulfilment_status'],
        unique=False,
    )
    op.create_index(
        op.f('ix_purchase_orders_invoicing_status'),
        'purchase_orders',
        ['invoicing_status'],
        unique=False,
    )

    # Normalized vendor-scoped document uniqueness matching app/ledger/duplicates.py.
    op.create_index(
        'uq_credit_notes_vendor_credit_note_number_norm',
        'credit_notes',
        ['vendor_id', sa.literal_column("upper(regexp_replace(btrim(credit_note_number), '\\s+', ' ', 'g'))")],
        unique=True,
    )
    op.create_index(
        'uq_delivery_receipts_vendor_delivery_number_norm',
        'delivery_receipts',
        ['vendor_id', sa.literal_column("upper(regexp_replace(btrim(delivery_number), '\\s+', ' ', 'g'))")],
        unique=True,
    )
    op.create_index(
        'uq_invoices_vendor_invoice_number_norm',
        'invoices',
        ['vendor_id', sa.literal_column("upper(regexp_replace(btrim(invoice_number), '\\s+', ' ', 'g'))")],
        unique=True,
    )
    op.create_index(
        'uq_purchase_orders_vendor_po_number_norm',
        'purchase_orders',
        ['vendor_id', sa.literal_column("upper(regexp_replace(btrim(po_number), '\\s+', ' ', 'g'))")],
        unique=True,
    )

    # Canonical match pair uniqueness prevents reversed (A,B)/(B,A) duplicates.
    op.create_index(
        'uq_matches_canonical_pair',
        'matches',
        [
            sa.literal_column('least(source_document_id, candidate_document_id)'),
            sa.literal_column('greatest(source_document_id, candidate_document_id)'),
        ],
        unique=True,
    )

    # At most one APPROVED reconciliation per invoice.
    op.create_index(
        'uq_reconciliations_approved_invoice',
        'reconciliations',
        ['invoice_id'],
        unique=True,
        postgresql_where=sa.text("status = 'APPROVED'"),
    )

    # Check constraints: SHA-256 lowercase hex, damaged <= received, and FX unity for same currency.
    op.create_check_constraint(
        'ck_documents_file_hash_sha256_hex',
        'documents',
        "file_hash ~ '^[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        'ck_delivery_items_damaged_le_received',
        'delivery_items',
        'damaged_quantity <= received_quantity',
    )
    op.create_check_constraint(
        'ck_purchase_orders_fx_rate_unity_same_currency',
        'purchase_orders',
        'currency <> base_currency OR fx_rate = 1',
    )
    op.create_check_constraint(
        'ck_invoices_fx_rate_unity_same_currency',
        'invoices',
        'currency <> base_currency OR fx_rate = 1',
    )
    op.create_check_constraint(
        'ck_credit_notes_fx_rate_unity_same_currency',
        'credit_notes',
        'currency <> base_currency OR fx_rate = 1',
    )

    # Close the TRUNCATE bypass on audit_logs (row-level triggers do not fire on TRUNCATE).
    op.execute(
        """
        CREATE TRIGGER trg_audit_logs_no_truncate
        BEFORE TRUNCATE ON audit_logs
        FOR EACH STATEMENT
        EXECUTE FUNCTION prevent_audit_log_mutation();
        """
    )


def downgrade() -> None:
    """Downgrade M1 hardening changes cleanly."""
    op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_no_truncate ON audit_logs;")

    op.drop_constraint('ck_credit_notes_fx_rate_unity_same_currency', 'credit_notes', type_='check')
    op.drop_constraint('ck_invoices_fx_rate_unity_same_currency', 'invoices', type_='check')
    op.drop_constraint('ck_purchase_orders_fx_rate_unity_same_currency', 'purchase_orders', type_='check')
    op.drop_constraint('ck_delivery_items_damaged_le_received', 'delivery_items', type_='check')
    op.drop_constraint('ck_documents_file_hash_sha256_hex', 'documents', type_='check')

    op.drop_index(
        'uq_reconciliations_approved_invoice',
        table_name='reconciliations',
        postgresql_where=sa.text("status = 'APPROVED'"),
    )
    op.drop_index('uq_matches_canonical_pair', table_name='matches')
    op.drop_index('uq_purchase_orders_vendor_po_number_norm', table_name='purchase_orders')
    op.drop_index('uq_invoices_vendor_invoice_number_norm', table_name='invoices')
    op.drop_index('uq_delivery_receipts_vendor_delivery_number_norm', table_name='delivery_receipts')
    op.drop_index('uq_credit_notes_vendor_credit_note_number_norm', table_name='credit_notes')

    op.drop_index(op.f('ix_purchase_orders_invoicing_status'), table_name='purchase_orders')
    op.drop_index(op.f('ix_purchase_orders_fulfilment_status'), table_name='purchase_orders')
    op.drop_column('purchase_orders', 'invoicing_status')
    op.drop_column('purchase_orders', 'fulfilment_status')

    op.drop_index(op.f('ix_reconciliation_deliveries_reconciliation_id'), table_name='reconciliation_deliveries')
    op.drop_index(op.f('ix_reconciliation_deliveries_delivery_receipt_id'), table_name='reconciliation_deliveries')
    op.drop_table('reconciliation_deliveries')

    bind = op.get_bind()
    po_invoicing_status_enum.drop(bind, checkfirst=True)
    po_fulfilment_status_enum.drop(bind, checkfirst=True)
