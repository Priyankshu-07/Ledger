from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _run_alembic(args: list[str], db_url: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed (code {result.returncode}):\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


async def test_migration_228096b3a576_handles_populated_reconciliations_and_downgrade() -> None:
    """Verify upgrade/downgrade round-trip on an isolated DB containing duplicate reconciliations."""
    settings = get_settings()
    base_url = settings.async_database_url
    admin_url = base_url.set(database="postgres")
    temp_db_name = f"ledger_mig_test_{uuid.uuid4().hex[:8]}"
    temp_db_url = base_url.set(database=temp_db_name)
    temp_db_url_str = temp_db_url.render_as_string(hide_password=False)

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with admin_engine.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{temp_db_name}"'))

    try:
        # 1. Upgrade isolated DB to revision just before 228096b3a576.
        _run_alembic(["upgrade", "859b695fb729"], temp_db_url_str)

        # 2. Seed populated historical reconciliations (multiple rows per invoice).
        temp_engine = create_async_engine(temp_db_url, poolclass=NullPool)
        try:
            async with temp_engine.begin() as conn:
                vendor_id = uuid.uuid4()
                inv1_id = uuid.uuid4()
                inv2_id = uuid.uuid4()

                await conn.execute(
                    text(
                        "INSERT INTO vendors (id, vendor_name, default_currency, is_active) "
                        "VALUES (:id, 'Mig Vendor', 'INR', true)"
                    ),
                    {"id": vendor_id},
                )
                for inv_id, inv_no in [(inv1_id, "INV-MIG-1"), (inv2_id, "INV-MIG-2")]:
                    await conn.execute(
                        text(
                            "INSERT INTO invoices (id, vendor_id, invoice_number, invoice_date, status, "
                            "currency, base_currency, fx_rate, subtotal, tax_amount, total_amount, "
                            "base_subtotal, base_tax_amount, base_total_amount) "
                            "VALUES (:id, :vid, :num, '2027-01-01', 'PENDING_VERIFICATION', "
                            "'INR', 'INR', 1, 100, 0, 100, 100, 0, 100)"
                        ),
                        {"id": inv_id, "vid": vendor_id, "num": inv_no},
                    )

                # Invoice 1 has older DISCREPANCY_FOUND, APPROVED, and newer PENDING_REVIEW -> APPROVED must win.
                rec1_old = uuid.uuid4()
                rec1_approved = uuid.uuid4()
                rec1_newer = uuid.uuid4()
                # Invoice 2 has older DISCREPANCY_FOUND and newer MATCHED -> newer MATCHED must win.
                rec2_old = uuid.uuid4()
                rec2_latest = uuid.uuid4()

                rows = [
                    (rec1_old, inv1_id, "DISCREPANCY_FOUND", False, datetime(2027, 1, 1, 9, 0, tzinfo=UTC)),
                    (rec1_approved, inv1_id, "APPROVED", True, datetime(2027, 1, 1, 10, 0, tzinfo=UTC)),
                    (rec1_newer, inv1_id, "PENDING_REVIEW", False, datetime(2027, 1, 1, 11, 0, tzinfo=UTC)),
                    (rec2_old, inv2_id, "DISCREPANCY_FOUND", False, datetime(2027, 1, 1, 9, 0, tzinfo=UTC)),
                    (rec2_latest, inv2_id, "MATCHED", True, datetime(2027, 1, 1, 12, 0, tzinfo=UTC)),
                ]
                for rid, iid, st, valid, ts in rows:
                    await conn.execute(
                        text(
                            "INSERT INTO reconciliations (id, invoice_id, status, is_financially_valid, "
                            "discrepancy_count, total_variance_amount, created_at, updated_at) "
                            "VALUES (:id, :iid, :st, :valid, 0, 0, :ts, :ts)"
                        ),
                        {"id": rid, "iid": iid, "st": st, "valid": valid, "ts": ts},
                    )

            # 3. Upgrade to 228096b3a576 on populated DB -> must succeed and preserve all 5 rows!
            _run_alembic(["upgrade", "head"], temp_db_url_str)

            async with temp_engine.connect() as conn:
                res = (
                    await conn.execute(
                        text("SELECT id, invoice_id, is_current, superseded_by_id FROM reconciliations")
                    )
                ).mappings().all()
                assert len(res) == 5
                by_id = {r["id"]: r for r in res}

                assert by_id[rec1_approved]["is_current"] is True
                assert by_id[rec1_approved]["superseded_by_id"] is None
                assert by_id[rec1_old]["is_current"] is False
                assert by_id[rec1_old]["superseded_by_id"] == rec1_approved
                assert by_id[rec1_newer]["is_current"] is False
                assert by_id[rec1_newer]["superseded_by_id"] == rec1_approved

                assert by_id[rec2_latest]["is_current"] is True
                assert by_id[rec2_latest]["superseded_by_id"] is None
                assert by_id[rec2_old]["is_current"] is False
                assert by_id[rec2_old]["superseded_by_id"] == rec2_latest

            # 4. Downgrade back to 859b695fb729 -> must preserve all 5 rows and drop new columns cleanly.
            _run_alembic(["downgrade", "859b695fb729"], temp_db_url_str)

            async with temp_engine.connect() as conn:
                count = (await conn.execute(text("SELECT count(*) FROM reconciliations"))).scalar_one()
                assert count == 5
                cols = {
                    r[0]
                    for r in (
                        await conn.execute(
                            text(
                                "SELECT column_name FROM information_schema.columns "
                                "WHERE table_name = 'reconciliations'"
                            )
                        )
                    ).all()
                }
                assert "is_current" not in cols
                assert "superseded_by_id" not in cols

            # 5. Upgrade back to head again to confirm full reversibility.
            _run_alembic(["upgrade", "head"], temp_db_url_str)
        finally:
            await temp_engine.dispose()
    finally:
        # Terminate any lingering connections to temp DB and drop it cleanly.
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
