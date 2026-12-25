"""Phase 13C-5 tests: F-06 (0003 downgrade guard) and F-04 (0007 transfer CHECK constraints)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from cloud_service.db import create_db_engine, transfers
from common.config import ROOT_DIR

EXPECTED_TRANSFER_CHECKS = {
    "ck_transfers_status_valid",
    "ck_transfers_quantity_positive",
    "ck_transfers_shipped_qty_non_negative",
    "ck_transfers_received_qty_non_negative",
    "ck_transfers_shipped_lte_quantity",
    "ck_transfers_dispatched_shipped_qty",
    "ck_transfers_cancelled_shipped_qty",
    "ck_transfers_received_accounting",
    "ck_transfers_shipped_dispatched_pair",
    "ck_transfers_received_timestamp",
}

TS1 = "2026-12-25T10:00:00+00:00"
TS2 = "2026-12-25T11:00:00+00:00"


def _postgres_url_configured() -> bool:
    return bool((os.getenv("TEST_POSTGRES_URL") or "").strip())


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.resolve().as_posix()}"


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    cfg.attributes["database_url"] = db_url
    return cfg


def _all_revision_ids(cfg: Config) -> list[str]:
    return [rev.revision for rev in ScriptDirectory.from_config(cfg).walk_revisions()]


def _pg_version_num_length(conn) -> int:
    length = conn.execute(
        text(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'alembic_version' "
            "AND column_name = 'version_num'"
        )
    ).scalar_one()
    return int(length)


def _insert_transfer_sql(
    conn,
    tid: str,
    *,
    quantity: int = 20,
    status: str = "APPROVED",
    shipped_qty=None,
    dispatched_at=None,
    received_qty=None,
    received_at=None,
) -> None:
    conn.execute(
        text(
            """
            INSERT INTO transfers (
                transfer_id, sim_day, created_at, from_store_id, to_store_id,
                product_id, quantity, status, shipped_qty, dispatched_at,
                received_qty, received_at, payload
            ) VALUES (
                :tid, 1, :ts, 'S3', 'S1',
                'P01', :quantity, :status, :shipped_qty, :dispatched_at,
                :received_qty, :received_at, '{}'
            )
            """
        ),
        {
            "tid": tid,
            "ts": TS1,
            "quantity": quantity,
            "status": status,
            "shipped_qty": shipped_qty,
            "dispatched_at": dispatched_at,
            "received_qty": received_qty,
            "received_at": received_at,
        },
    )


def _assert_all_checks_enforced(engine) -> None:
    # Seed valid baseline rows including legacy NULL cases and over-receipt.
    with engine.begin() as conn:
        _insert_transfer_sql(conn, "V-PROP", status="PROPOSED")
        _insert_transfer_sql(conn, "V-APP", status="APPROVED")
        _insert_transfer_sql(conn, "V-REJ", status="REJECTED")
        _insert_transfer_sql(conn, "V-EXP", status="EXPIRED")
        _insert_transfer_sql(conn, "V-CANC", status="CANCELLED", shipped_qty=0, dispatched_at=TS1)
        _insert_transfer_sql(conn, "V-DISP-LEG", status="DISPATCHED")
        _insert_transfer_sql(conn, "V-DISP-PART", quantity=30, status="DISPATCHED", shipped_qty=12, dispatched_at=TS1)
        _insert_transfer_sql(conn, "V-RECV-LEG", status="RECEIVED", received_at=TS2)
        _insert_transfer_sql(conn, "V-RECV-ZERO", quantity=10, status="RECEIVED", shipped_qty=10, dispatched_at=TS1, received_qty=0, received_at=TS2)
        _insert_transfer_sql(conn, "V-RECV-OVER", quantity=10, status="RECEIVED", shipped_qty=10, dispatched_at=TS1, received_qty=15, received_at=TS2)

    invalid_inserts = [
        ("BAD-STATUS", dict(status="PENDING")),
        ("BAD-QTY-0", dict(quantity=0)),
        ("BAD-QTY-NEG", dict(quantity=-5)),
        ("BAD-SHIP-NEG", dict(status="DISPATCHED", shipped_qty=-1, dispatched_at=TS1)),
        ("BAD-RECV-NEG", dict(status="RECEIVED", shipped_qty=10, dispatched_at=TS1, received_qty=-1, received_at=TS2)),
        ("BAD-SHIP-GT-QTY", dict(quantity=10, status="DISPATCHED", shipped_qty=11, dispatched_at=TS1)),
        ("BAD-DISP-ZERO", dict(status="DISPATCHED", shipped_qty=0, dispatched_at=TS1)),
        ("BAD-CANC-NULL", dict(status="CANCELLED")),
        ("BAD-CANC-POS", dict(status="CANCELLED", shipped_qty=5, dispatched_at=TS1)),
        ("BAD-RECV-HALF-1", dict(status="RECEIVED", shipped_qty=None, dispatched_at=None, received_qty=5, received_at=TS2)),
        ("BAD-RECV-HALF-2", dict(status="RECEIVED", shipped_qty=10, dispatched_at=TS1, received_qty=None, received_at=TS2)),
        ("BAD-PAIR-1", dict(status="DISPATCHED", shipped_qty=10, dispatched_at=None)),
        ("BAD-PAIR-2", dict(status="DISPATCHED", shipped_qty=None, dispatched_at=TS1)),
        ("BAD-RECV-NO-TS", dict(status="RECEIVED", shipped_qty=10, dispatched_at=TS1, received_qty=10, received_at=None)),
    ]
    for tid, kwargs in invalid_inserts:
        with pytest.raises(IntegrityError, match="."):
            with engine.begin() as conn:
                _insert_transfer_sql(conn, tid, **kwargs)

    # Invalid UPDATE cases must also be rejected at the database level.
    invalid_updates = [
        ("UPDATE transfers SET status = 'UNKNOWN' WHERE transfer_id = 'V-APP'",),
        ("UPDATE transfers SET quantity = 0 WHERE transfer_id = 'V-APP'",),
        ("UPDATE transfers SET shipped_qty = 25, dispatched_at = '2026-12-25T10:00:00+00:00' WHERE transfer_id = 'V-APP'",),
        ("UPDATE transfers SET status = 'CANCELLED', shipped_qty = NULL, dispatched_at = NULL WHERE transfer_id = 'V-APP'",),
        ("UPDATE transfers SET status = 'DISPATCHED', shipped_qty = 0, dispatched_at = '2026-12-25T10:00:00+00:00' WHERE transfer_id = 'V-APP'",),
        ("UPDATE transfers SET received_at = NULL WHERE transfer_id = 'V-RECV-OVER'",),
    ]
    for (sql,) in invalid_updates:
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text(sql))


def test_sqlalchemy_metadata_declares_all_transfer_checks() -> None:
    declared = {
        c.name for c in transfers.constraints if getattr(c, "name", None) in EXPECTED_TRANSFER_CHECKS
    }
    assert declared == EXPECTED_TRANSFER_CHECKS


def test_ensure_alembic_version_width_noop_on_sqlite(tmp_path: Path) -> None:
    import ast

    # Extract only the helper definition via AST to avoid running env.py's module-level context block.
    src = (ROOT_DIR / "alembic" / "env.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="alembic/env.py")
    fn_node = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_ensure_alembic_version_width"
    )
    mod = ast.Module(body=[fn_node], type_ignores=[])
    ns: dict[str, object] = {"ALEMBIC_VERSION_NUM_LENGTH": 64, "inspect": inspect, "text": text}
    exec(compile(mod, "alembic/env.py", "exec"), ns)
    ensure_fn = ns["_ensure_alembic_version_width"]

    engine = create_db_engine(_sqlite_url(tmp_path / "noop_version.db"))
    try:
        with engine.begin() as conn:
            ensure_fn(conn)  # type: ignore[operator]
            assert not inspect(conn).has_table("alembic_version")
    finally:
        engine.dispose()


def test_sqlite_f06_0003_downgrade_guard(tmp_path: Path) -> None:
    # 1. Clean downgrade succeeds when no CANCELLED rows and all 4 accounting fields are NULL.
    clean_db = _sqlite_url(tmp_path / "f06_clean.db")
    clean_cfg = _alembic_config(clean_db)
    command.upgrade(clean_cfg, "0003_transfer_dispatch_accounting")
    eng = create_db_engine(clean_db)
    try:
        with eng.begin() as conn:
            _insert_transfer_sql(conn, "CLEAN-1", status="APPROVED")
            _insert_transfer_sql(conn, "CLEAN-2", status="DISPATCHED")
    finally:
        eng.dispose()
    command.downgrade(clean_cfg, "0002_transfer_approval")
    eng = create_db_engine(clean_db)
    try:
        cols = {c["name"] for c in inspect(eng).get_columns("transfers")}
        assert "shipped_qty" not in cols
        with eng.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM transfers")).scalar_one() == 2
    finally:
        eng.dispose()

    # 2. CANCELLED row blocks downgrade with exact counts and preserves schema & data.
    canc_db = _sqlite_url(tmp_path / "f06_canc.db")
    canc_cfg = _alembic_config(canc_db)
    command.upgrade(canc_cfg, "0003_transfer_dispatch_accounting")
    eng = create_db_engine(canc_db)
    try:
        with eng.begin() as conn:
            _insert_transfer_sql(conn, "C-1", status="CANCELLED", shipped_qty=0, dispatched_at=TS1)
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match=r"1 row\(s\) with status='CANCELLED'.*1 row\(s\) with non-NULL"):
        command.downgrade(canc_cfg, "0002_transfer_approval")
    eng = create_db_engine(canc_db)
    try:
        assert "shipped_qty" in {c["name"] for c in inspect(eng).get_columns("transfers")}
        with eng.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0003_transfer_dispatch_accounting"
            assert conn.execute(text("SELECT status, shipped_qty FROM transfers WHERE transfer_id='C-1'")).one() == ("CANCELLED", 0)
    finally:
        eng.dispose()

    # 3. Non-NULL accounting field without CANCELLED still blocks downgrade.
    acct_db = _sqlite_url(tmp_path / "f06_acct.db")
    acct_cfg = _alembic_config(acct_db)
    command.upgrade(acct_cfg, "0003_transfer_dispatch_accounting")
    eng = create_db_engine(acct_db)
    try:
        with eng.begin() as conn:
            _insert_transfer_sql(conn, "A-1", status="DISPATCHED", shipped_qty=8, dispatched_at=TS1)
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match=r"0 row\(s\) with status='CANCELLED'.*1 row\(s\) with non-NULL"):
        command.downgrade(acct_cfg, "0002_transfer_approval")
    eng = create_db_engine(acct_db)
    try:
        assert "shipped_qty" in {c["name"] for c in inspect(eng).get_columns("transfers")}
        with eng.connect() as conn:
            assert conn.execute(text("SELECT shipped_qty FROM transfers WHERE transfer_id='A-1'")).scalar_one() == 8
    finally:
        eng.dispose()


def test_sqlite_migration_0007_preserves_child_tables_and_enforces_checks(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "f04_sqlite.db")
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "0006_delivery_offers")

    engine = create_db_engine(db_url)
    try:
        with engine.begin() as conn:
            _insert_transfer_sql(conn, "T-APP", quantity=20, status="APPROVED")
            _insert_transfer_sql(conn, "T-LEG-DISP", quantity=20, status="DISPATCHED")
            _insert_transfer_sql(conn, "T-LEG-RECV", quantity=20, status="RECEIVED", received_at=TS2)
            _insert_transfer_sql(conn, "T-CANC", quantity=20, status="CANCELLED", shipped_qty=0, dispatched_at=TS1)
            _insert_transfer_sql(conn, "T-OVER", quantity=10, status="RECEIVED", shipped_qty=10, dispatched_at=TS1, received_qty=14, received_at=TS2)
            conn.execute(
                text(
                    "INSERT INTO delivery_log (transfer_id, store_id, delivered_at) "
                    "VALUES ('T-APP', 'S3', :ts), ('T-LEG-DISP', 'S1', :ts)"
                ),
                {"ts": TS1},
            )
            conn.execute(
                text(
                    "INSERT INTO delivery_acknowledgements (transfer_id, store_id, stage, delivery_id, acknowledged_at) "
                    "VALUES ('T-APP', 'S3', 'DONOR_OUT', 'T-APP:S3:DONOR_OUT', :ts)"
                ),
                {"ts": TS1},
            )
            conn.execute(
                text(
                    "INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at) "
                    "VALUES ('T-APP', 'S3', 'DONOR_OUT', 'T-APP:S3:DONOR_OUT', :ts), "
                    "('T-OVER', 'S1', 'RECEIVER_IN', 'T-OVER:S1:RECEIVER_IN', :ts)"
                ),
                {"ts": TS1},
            )
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_db_engine(db_url)
    try:
        check_names = {c.get("name") for c in inspect(engine).get_check_constraints("transfers")}
        assert EXPECTED_TRANSFER_CHECKS.issubset(check_names)
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0007_transfer_check_constraints"
            assert conn.execute(text("SELECT COUNT(*) FROM transfers")).scalar_one() == 5
            assert conn.execute(text("SELECT transfer_id, store_id FROM delivery_log ORDER BY transfer_id")).fetchall() == [
                ("T-APP", "S3"),
                ("T-LEG-DISP", "S1"),
            ]
            assert conn.execute(text("SELECT transfer_id, delivery_id FROM delivery_acknowledgements")).fetchall() == [
                ("T-APP", "T-APP:S3:DONOR_OUT"),
            ]
            assert conn.execute(text("SELECT transfer_id, delivery_id FROM delivery_offers ORDER BY transfer_id")).fetchall() == [
                ("T-APP", "T-APP:S3:DONOR_OUT"),
                ("T-OVER", "T-OVER:S1:RECEIVER_IN"),
            ]
        _assert_all_checks_enforced(engine)
    finally:
        engine.dispose()

    # Downgrade 0007 -> 0006 preserves all transfers & child tables and keeps foreign_keys=ON.
    command.downgrade(cfg, "0006_delivery_offers")
    engine = create_db_engine(db_url)
    try:
        check_names_after = {c.get("name") for c in inspect(engine).get_check_constraints("transfers")}
        assert EXPECTED_TRANSFER_CHECKS.isdisjoint(check_names_after)
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_log")).scalar_one() == 2
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_acknowledgements")).scalar_one() == 1
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_offers")).scalar_one() == 2
    finally:
        engine.dispose()

    # Re-upgrade to head succeeds idempotently.
    command.upgrade(cfg, "head")


def test_sqlite_migration_0007_preflight_refuses_bad_existing_rows_without_rewrite(
    tmp_path: Path,
) -> None:
    db_url = _sqlite_url(tmp_path / "f04_bad_existing.db")
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "0006_delivery_offers")
    engine = create_db_engine(db_url)
    try:
        with engine.begin() as conn:
            _insert_transfer_sql(conn, "BAD-PRE", status="CANCELLED", shipped_qty=None, dispatched_at=None)
    finally:
        engine.dispose()

    with pytest.raises(RuntimeError, match="ck_transfers_cancelled_shipped_qty=1"):
        command.upgrade(cfg, "head")

    engine = create_db_engine(db_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0006_delivery_offers"
            row = conn.execute(
                text("SELECT status, shipped_qty FROM transfers WHERE transfer_id='BAD-PRE'")
            ).one()
            assert row == ("CANCELLED", None)
    finally:
        engine.dispose()


@pytest.mark.skipif(
    not _postgres_url_configured(),
    reason="TEST_POSTGRES_URL not set; live PostgreSQL 16 verification deferred",
)
def test_postgres_migration_0007_constraints_and_roundtrip() -> None:
    url = os.environ["TEST_POSTGRES_URL"].strip()
    cfg = _alembic_config(url)
    expected_log = [("V-APP", "S3"), ("V-DISP-LEG", "S1")]
    expected_acks = [("V-APP", "S3", "DONOR_OUT", "V-APP:S3:DONOR_OUT")]
    expected_offers = [
        ("V-APP", "S3", "DONOR_OUT", "V-APP:S3:DONOR_OUT"),
        ("V-RECV-OVER", "S1", "RECEIVER_IN", "V-RECV-OVER:S1:RECEIVER_IN"),
    ]

    def _assert_child_rows(conn) -> None:
        log_rows = conn.execute(
            text("SELECT transfer_id, store_id FROM delivery_log ORDER BY transfer_id, store_id")
        ).fetchall()
        ack_rows = conn.execute(
            text(
                "SELECT transfer_id, store_id, stage, delivery_id "
                "FROM delivery_acknowledgements ORDER BY transfer_id, store_id, stage"
            )
        ).fetchall()
        offer_rows = conn.execute(
            text(
                "SELECT transfer_id, store_id, stage, delivery_id "
                "FROM delivery_offers ORDER BY transfer_id, store_id, stage"
            )
        ).fetchall()
        assert log_rows == expected_log
        assert ack_rows == expected_acks
        assert offer_rows == expected_offers
        # No duplicate delivery_ids and no orphan child rows referencing missing transfers.
        for tbl in ("delivery_acknowledgements", "delivery_offers"):
            dup_count = conn.execute(
                text(f"SELECT COUNT(*) FROM (SELECT delivery_id FROM {tbl} GROUP BY delivery_id HAVING COUNT(*) > 1) d")
            ).scalar_one()
            assert dup_count == 0
        for tbl in ("delivery_log", "delivery_acknowledgements", "delivery_offers"):
            orphan_count = conn.execute(
                text(
                    f"SELECT COUNT(*) FROM {tbl} c "
                    "LEFT JOIN transfers t ON t.transfer_id = c.transfer_id "
                    "WHERE t.transfer_id IS NULL"
                )
            ).scalar_one()
            assert orphan_count == 0

    try:
        # Reproduce an existing PostgreSQL database at revision 0002 with VARCHAR(32) alembic_version.
        command.upgrade(cfg, "0002_transfer_approval")
        engine = create_db_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(32)")
                )
                assert _pg_version_num_length(conn) == 32
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0002_transfer_approval"
        finally:
            engine.dispose()

        # Upgrade from pre-existing VARCHAR(32) 0002 -> head must auto-widen and pass 0003..0007.
        command.upgrade(cfg, "head")
        all_revs = _all_revision_ids(cfg)
        max_rev_len = max(len(r) for r in all_revs)
        engine = create_db_engine(url)
        try:
            with engine.connect() as conn:
                widened_len = _pg_version_num_length(conn)
                assert widened_len >= 64
                assert widened_len >= max_rev_len
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0007_transfer_check_constraints"
            check_names = {c.get("name") for c in inspect(engine).get_check_constraints("transfers")}
            assert EXPECTED_TRANSFER_CHECKS.issubset(check_names)
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM transfers WHERE transfer_id LIKE 'V-%' OR transfer_id LIKE 'BAD-%'"))
            _assert_all_checks_enforced(engine)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO delivery_log (transfer_id, store_id, delivered_at) "
                        "VALUES ('V-APP', 'S3', :ts), ('V-DISP-LEG', 'S1', :ts)"
                    ),
                    {"ts": TS1},
                )
                conn.execute(
                    text(
                        "INSERT INTO delivery_acknowledgements (transfer_id, store_id, stage, delivery_id, acknowledged_at) "
                        "VALUES ('V-APP', 'S3', 'DONOR_OUT', 'V-APP:S3:DONOR_OUT', :ts)"
                    ),
                    {"ts": TS1},
                )
                conn.execute(
                    text(
                        "INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at) "
                        "VALUES ('V-APP', 'S3', 'DONOR_OUT', 'V-APP:S3:DONOR_OUT', :ts), "
                        "('V-RECV-OVER', 'S1', 'RECEIVER_IN', 'V-RECV-OVER:S1:RECEIVER_IN', :ts)"
                    ),
                    {"ts": TS1},
                )
                _assert_child_rows(conn)
        finally:
            engine.dispose()

        # Downgrade 0007 -> 0006 preserves child rows and removes only 0007 CHECK constraints.
        command.downgrade(cfg, "0006_delivery_offers")
        engine = create_db_engine(url)
        try:
            check_names_down = {c.get("name") for c in inspect(engine).get_check_constraints("transfers")}
            assert EXPECTED_TRANSFER_CHECKS.isdisjoint(check_names_down)
            with engine.connect() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0006_delivery_offers"
                _assert_child_rows(conn)
        finally:
            engine.dispose()

        # Re-upgrade 0006 -> 0007 restores all 10 constraints and preserves all child rows.
        command.upgrade(cfg, "head")
        engine = create_db_engine(url)
        try:
            check_names_up = {c.get("name") for c in inspect(engine).get_check_constraints("transfers")}
            assert EXPECTED_TRANSFER_CHECKS.issubset(check_names_up)
            with engine.connect() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0007_transfer_check_constraints"
                _assert_child_rows(conn)
        finally:
            engine.dispose()
    finally:
        command.upgrade(cfg, "head")
        engine = create_db_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM transfers WHERE transfer_id LIKE 'V-%' OR transfer_id LIKE 'BAD-%'"))
        finally:
            engine.dispose()


@pytest.mark.skipif(
    not _postgres_url_configured(),
    reason="TEST_POSTGRES_URL not set; live PostgreSQL 16 verification deferred",
)
def test_postgres_f06_0003_downgrade_guard() -> None:
    url = os.environ["TEST_POSTGRES_URL"].strip()
    cfg = _alembic_config(url)
    try:
        # Case A: Clean fresh database upgraded to 0003 (no CANCELLED rows, all 4 accounting fields NULL).
        command.upgrade(cfg, "0003_transfer_dispatch_accounting")
        all_revs = _all_revision_ids(cfg)
        max_rev_len = max(len(r) for r in all_revs)
        engine = create_db_engine(url)
        try:
            with engine.begin() as conn:
                version_len = _pg_version_num_length(conn)
                assert version_len >= 64
                assert version_len >= max_rev_len
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0003_transfer_dispatch_accounting"
                conn.execute(text("DELETE FROM transfers WHERE transfer_id LIKE 'PG-F06-%'"))
                _insert_transfer_sql(conn, "PG-F06-CLEAN-1", status="APPROVED")
                _insert_transfer_sql(conn, "PG-F06-CLEAN-2", status="DISPATCHED")
                assert conn.execute(text("SELECT COUNT(*) FROM transfers WHERE status = 'CANCELLED'")).scalar_one() == 0
                assert conn.execute(
                    text(
                        "SELECT COUNT(*) FROM transfers "
                        "WHERE shipped_qty IS NOT NULL OR dispatched_at IS NOT NULL "
                        "OR received_qty IS NOT NULL OR received_at IS NOT NULL"
                    )
                ).scalar_one() == 0
        finally:
            engine.dispose()

        command.downgrade(cfg, "0002_transfer_approval")
        engine = create_db_engine(url)
        try:
            cols_0002 = {c["name"] for c in inspect(engine).get_columns("transfers")}
            for col in ("shipped_qty", "dispatched_at", "received_qty", "received_at"):
                assert col not in cols_0002
            with engine.connect() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0002_transfer_approval"
                assert conn.execute(
                    text("SELECT transfer_id, status FROM transfers WHERE transfer_id LIKE 'PG-F06-CLEAN-%' ORDER BY transfer_id")
                ).fetchall() == [("PG-F06-CLEAN-1", "APPROVED"), ("PG-F06-CLEAN-2", "DISPATCHED")]
        finally:
            engine.dispose()

        # Re-upgrade to 0003 and clean up Case A rows before testing refusals.
        command.upgrade(cfg, "0003_transfer_dispatch_accounting")
        engine = create_db_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM transfers WHERE transfer_id LIKE 'PG-F06-CLEAN-%'"))
                _insert_transfer_sql(conn, "PG-F06-C", status="CANCELLED", shipped_qty=0, dispatched_at=TS1)
        finally:
            engine.dispose()

        # Case B: CANCELLED row refuses downgrade, preserving revision, schema, and row data.
        with pytest.raises(RuntimeError, match=r"1 row\(s\) with status='CANCELLED'.*1 row\(s\) with non-NULL"):
            command.downgrade(cfg, "0002_transfer_approval")

        engine = create_db_engine(url)
        try:
            cols_after_b = {c["name"] for c in inspect(engine).get_columns("transfers")}
            for col in ("shipped_qty", "dispatched_at", "received_qty", "received_at"):
                assert col in cols_after_b
            with engine.connect() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0003_transfer_dispatch_accounting"
                assert conn.execute(
                    text("SELECT status, shipped_qty FROM transfers WHERE transfer_id = 'PG-F06-C'")
                ).one() == ("CANCELLED", 0)
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM transfers WHERE transfer_id = 'PG-F06-C'"))
                _insert_transfer_sql(conn, "PG-F06-A", status="DISPATCHED", shipped_qty=5, dispatched_at=TS1)
        finally:
            engine.dispose()

        # Case C: Non-NULL accounting history without CANCELLED refuses downgrade, preserving everything.
        with pytest.raises(RuntimeError, match=r"0 row\(s\) with status='CANCELLED'.*1 row\(s\) with non-NULL"):
            command.downgrade(cfg, "0002_transfer_approval")

        engine = create_db_engine(url)
        try:
            cols_after_c = {c["name"] for c in inspect(engine).get_columns("transfers")}
            for col in ("shipped_qty", "dispatched_at", "received_qty", "received_at"):
                assert col in cols_after_c
            with engine.connect() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0003_transfer_dispatch_accounting"
                assert conn.execute(
                    text("SELECT status, shipped_qty FROM transfers WHERE transfer_id = 'PG-F06-A'")
                ).one() == ("DISPATCHED", 5)
        finally:
            engine.dispose()
    finally:
        command.upgrade(cfg, "head")
        engine = create_db_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM transfers WHERE transfer_id LIKE 'PG-F06-%'"))
        finally:
            engine.dispose()
