"""
Durable per-store SQLite ledger for the edge service (Phase 7 / Q13).

Uses Python's standard-library ``sqlite3`` module (zero extra dependencies)
with:
- ``PRAGMA journal_mode=WAL`` and ``PRAGMA synchronous=FULL`` for crash safety
- ``PRAGMA quick_check`` on open (fail-loud on corruption; never silently wipes)
- ``PRAGMA user_version`` forward migrations (refuses newer unknown schemas)
- Store-ID verification so one store can never open another store's ledger file
- Atomic ``BEGIN IMMEDIATE`` transactions for tick saves, transfer application,
  and durable outbox entries
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence

from common.logging_config import redact_sensitive_text
from common.schemas import utc_now
from edge_service.local_state import InventorySnapshot, ProductSnapshot, Shipment

SCHEMA_VERSION = 3
DEFAULT_OUTBOX_MAX_ATTEMPTS = 8
DEFAULT_OUTBOX_BACKOFF_BASE_SECONDS = 30.0
DEFAULT_OUTBOX_BACKOFF_MAX_SECONDS = 1800.0


def _format_utc_iso(dt: datetime) -> str:
    """Format a datetime as fixed-width UTC ISO-8601 for exact SQLite ordering."""
    if dt.tzinfo is None:
        normalized = dt.replace(tzinfo=timezone.utc)
    else:
        normalized = dt.astimezone(timezone.utc)
    return normalized.isoformat(timespec="microseconds")


class LedgerCorruptionError(RuntimeError):
    """Raised when an edge SQLite ledger fails integrity or payload checks."""


class LedgerSchemaVersionError(ValueError):
    """Raised when a ledger DB uses a newer schema version than this code knows."""


@dataclass
class EdgeCounters:
    transfers_in: int = 0
    transfers_out: int = 0
    units_in: int = 0
    units_out: int = 0
    offline_ticks: int = 0
    last_synced_day: int = -1


@dataclass
class StoredEdgeState:
    inventory: InventorySnapshot
    counters: EdgeCounters


@dataclass
class AppliedTransferRecord:
    transfer_id: str
    direction: str  # "OUT" | "IN"
    product_id: str
    recommended_qty: int
    actual_qty: int
    applied_day: int


@dataclass
class OutboxItem:
    dedupe_key: str
    kind: str  # "RECEIPT_CONFIRM" | "SALES_BATCH" | "DISPATCH_CONFIRM"
    payload: Dict[str, object]
    sim_day: int


@dataclass
class OutboxRow:
    event_id: int
    dedupe_key: str
    kind: str
    payload: Dict[str, object]
    sim_day: int
    attempts: int
    last_error: str
    created_at: str
    failure_class: str = ""
    next_attempt_at: Optional[str] = None
    quarantined_at: Optional[str] = None


_SCHEMA_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS edge_meta (
        id                    INTEGER PRIMARY KEY CHECK (id = 1),
        store_id              TEXT    NOT NULL,
        sim_day               INTEGER NOT NULL,
        current_date          TEXT    NOT NULL,
        holding_cost_accrued  REAL    NOT NULL DEFAULT 0.0,
        transfers_in          INTEGER NOT NULL DEFAULT 0,
        transfers_out         INTEGER NOT NULL DEFAULT 0,
        units_in              INTEGER NOT NULL DEFAULT 0,
        units_out             INTEGER NOT NULL DEFAULT 0,
        offline_ticks         INTEGER NOT NULL DEFAULT 0,
        last_synced_day       INTEGER NOT NULL DEFAULT -1,
        updated_at            TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS product_state (
        product_id            TEXT    PRIMARY KEY,
        on_hand               INTEGER NOT NULL CHECK (on_hand >= 0),
        units_lost_today      INTEGER NOT NULL DEFAULT 0 CHECK (units_lost_today >= 0),
        units_sold_total      INTEGER NOT NULL DEFAULT 0 CHECK (units_sold_total >= 0),
        units_lost_total      INTEGER NOT NULL DEFAULT 0 CHECK (units_lost_total >= 0),
        stockout_days         INTEGER NOT NULL DEFAULT 0 CHECK (stockout_days >= 0),
        recent_sales_json     TEXT    NOT NULL,
        censored_days_json    TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shipments (
        shipment_id           INTEGER PRIMARY KEY AUTOINCREMENT,
        arrival_day           INTEGER NOT NULL,
        product_id            TEXT    NOT NULL,
        quantity              INTEGER NOT NULL CHECK (quantity > 0),
        source                TEXT    NOT NULL CHECK (source IN ('supplier', 'transfer')),
        reference             TEXT    NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS applied_transfers (
        transfer_id           TEXT    PRIMARY KEY,
        direction             TEXT    NOT NULL CHECK (direction IN ('OUT', 'IN')),
        product_id            TEXT    NOT NULL,
        recommended_qty       INTEGER NOT NULL CHECK (recommended_qty >= 0),
        actual_qty            INTEGER NOT NULL CHECK (actual_qty >= 0),
        applied_day           INTEGER NOT NULL,
        applied_at            TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS outbox_events (
        event_id              INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe_key            TEXT    NOT NULL UNIQUE,
        kind                  TEXT    NOT NULL CHECK (kind IN ('RECEIPT_CONFIRM', 'SALES_BATCH')),
        payload_json          TEXT    NOT NULL,
        sim_day               INTEGER NOT NULL,
        attempts              INTEGER NOT NULL DEFAULT 0,
        last_error            TEXT    NOT NULL DEFAULT '',
        created_at            TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS local_alerts (
        id                    INTEGER PRIMARY KEY CHECK (id = 1),
        sim_day               INTEGER NOT NULL,
        alerts_json           TEXT    NOT NULL,
        updated_at            TEXT    NOT NULL
    )
    """,
)

_SCHEMA_V2_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE outbox_events_v2 (
        event_id              INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe_key            TEXT    NOT NULL UNIQUE,
        kind                  TEXT    NOT NULL CHECK (kind IN ('RECEIPT_CONFIRM', 'SALES_BATCH', 'DISPATCH_CONFIRM')),
        payload_json          TEXT    NOT NULL,
        sim_day               INTEGER NOT NULL,
        attempts              INTEGER NOT NULL DEFAULT 0,
        last_error            TEXT    NOT NULL DEFAULT '',
        created_at            TEXT    NOT NULL
    )
    """,
    """
    INSERT INTO outbox_events_v2 (
        event_id, dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
    )
    SELECT
        event_id, dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
    FROM outbox_events
    """,
    "DROP TABLE outbox_events",
    "ALTER TABLE outbox_events_v2 RENAME TO outbox_events",
)

_SCHEMA_V3_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE outbox_events ADD COLUMN failure_class TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE outbox_events ADD COLUMN next_attempt_at TEXT",
    "ALTER TABLE outbox_events ADD COLUMN quarantined_at TEXT",
    """
    CREATE INDEX IF NOT EXISTS ix_outbox_eligible
    ON outbox_events (quarantined_at, next_attempt_at, event_id)
    """,
)

_MIGRATIONS: Dict[int, tuple[str, ...]] = {
    1: _SCHEMA_V1_STATEMENTS,
    2: _SCHEMA_V2_STATEMENTS,
    3: _SCHEMA_V3_STATEMENTS,
}


class EdgeLedgerStore:
    """Crash-safe per-store SQLite ledger managing state, idempotency, and outbox."""

    def __init__(self, db_path: str | Path, store_id: str) -> None:
        self.store_id = store_id
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None

        try:
            conn = sqlite3.connect(
                str(self.db_path),
                isolation_level=None,
                timeout=5.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            self._conn = conn

            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")

            self._verify_integrity()
            self._migrate()
            self._verify_store_identity()
        except (LedgerCorruptionError, LedgerSchemaVersionError, ValueError):
            self.close()
            raise
        except sqlite3.DatabaseError as exc:
            self.close()
            raise LedgerCorruptionError(
                f"Edge ledger '{self.db_path}' failed to open or is corrupted: {exc}. "
                "Restore a backup or pass --reset-ledger to start fresh."
            ) from exc
        except Exception:
            self.close()
            raise

    # -------------------------------------------------------------- internals
    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError(f"Edge ledger '{self.db_path}' is already closed")
        return self._conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._require_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _verify_integrity(self) -> None:
        conn = self._require_conn()
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise LedgerCorruptionError(
                f"Edge ledger '{self.db_path}' failed integrity check: {exc}. "
                "Restore a backup or pass --reset-ledger to start fresh."
            ) from exc
        if len(rows) != 1 or str(rows[0][0]).lower() != "ok":
            details = "; ".join(str(r[0]) for r in rows[:3])
            raise LedgerCorruptionError(
                f"Edge ledger '{self.db_path}' is corrupted ({details}). "
                "Restore a backup or pass --reset-ledger to start fresh."
            )

    def _migrate(self) -> None:
        conn = self._require_conn()
        current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current_version > SCHEMA_VERSION:
            raise LedgerSchemaVersionError(
                f"Edge ledger '{self.db_path}' has schema version {current_version}, "
                f"newer than supported version {SCHEMA_VERSION}."
            )
        if current_version == SCHEMA_VERSION:
            return
        with self._transaction() as tx:
            for version in range(current_version + 1, SCHEMA_VERSION + 1):
                for ddl in _MIGRATIONS[version]:
                    tx.execute(ddl)
                tx.execute(f"PRAGMA user_version = {version}")

    def _verify_store_identity(self) -> None:
        conn = self._require_conn()
        row = conn.execute("SELECT store_id FROM edge_meta WHERE id = 1").fetchone()
        if row is not None and str(row["store_id"]) != self.store_id:
            raise ValueError(
                f"Edge ledger '{self.db_path}' belongs to store '{row['store_id']}', "
                f"not '{self.store_id}'"
            )

    @staticmethod
    def _write_inventory_rows(
        tx: sqlite3.Connection,
        snapshot: InventorySnapshot,
        counters: EdgeCounters,
        now_iso: str,
    ) -> None:
        tx.execute(
            """
            INSERT INTO edge_meta (
                id, store_id, sim_day, current_date, holding_cost_accrued,
                transfers_in, transfers_out, units_in, units_out,
                offline_ticks, last_synced_day, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                store_id = excluded.store_id,
                sim_day = excluded.sim_day,
                current_date = excluded.current_date,
                holding_cost_accrued = excluded.holding_cost_accrued,
                transfers_in = excluded.transfers_in,
                transfers_out = excluded.transfers_out,
                units_in = excluded.units_in,
                units_out = excluded.units_out,
                offline_ticks = excluded.offline_ticks,
                last_synced_day = excluded.last_synced_day,
                updated_at = excluded.updated_at
            """,
            (
                snapshot.store_id,
                int(snapshot.sim_day),
                snapshot.current_date.isoformat(),
                float(snapshot.holding_cost_accrued),
                int(counters.transfers_in),
                int(counters.transfers_out),
                int(counters.units_in),
                int(counters.units_out),
                int(counters.offline_ticks),
                int(counters.last_synced_day),
                now_iso,
            ),
        )

        tx.executemany(
            """
            INSERT INTO product_state (
                product_id, on_hand, units_lost_today, units_sold_total,
                units_lost_total, stockout_days, recent_sales_json, censored_days_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(product_id) DO UPDATE SET
                on_hand = excluded.on_hand,
                units_lost_today = excluded.units_lost_today,
                units_sold_total = excluded.units_sold_total,
                units_lost_total = excluded.units_lost_total,
                stockout_days = excluded.stockout_days,
                recent_sales_json = excluded.recent_sales_json,
                censored_days_json = excluded.censored_days_json
            """,
            [
                (
                    p.product_id,
                    int(p.on_hand),
                    int(p.units_lost_today),
                    int(p.units_sold_total),
                    int(p.units_lost_total),
                    int(p.stockout_days),
                    json.dumps([float(v) for v in p.recent_sales]),
                    json.dumps([bool(c) for c in p.censored_days]),
                )
                for p in snapshot.products
            ],
        )

        tx.execute("DELETE FROM shipments")
        if snapshot.shipments:
            tx.executemany(
                """
                INSERT INTO shipments (arrival_day, product_id, quantity, source, reference)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(s.arrival_day),
                        s.product_id,
                        int(s.quantity),
                        s.source,
                        s.reference,
                    )
                    for s in snapshot.shipments
                ],
            )

    @staticmethod
    def _insert_outbox_items(
        tx: sqlite3.Connection,
        items: Sequence[OutboxItem],
        now_iso: str,
    ) -> None:
        if not items:
            return
        tx.executemany(
            """
            INSERT INTO outbox_events (
                dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
            ) VALUES (?, ?, ?, ?, 0, '', ?)
            ON CONFLICT(dedupe_key) DO NOTHING
            """,
            [
                (
                    item.dedupe_key,
                    item.kind,
                    json.dumps(item.payload),
                    int(item.sim_day),
                    now_iso,
                )
                for item in items
            ],
        )

    # ------------------------------------------------------------- public API
    def exists_state(self) -> bool:
        row = self._require_conn().execute(
            "SELECT 1 FROM edge_meta WHERE id = 1"
        ).fetchone()
        return row is not None

    def load_state(self, expected_product_ids: Sequence[str]) -> Optional[StoredEdgeState]:
        """Load persisted inventory snapshot and counters, validating integrity."""
        conn = self._require_conn()
        meta = conn.execute("SELECT * FROM edge_meta WHERE id = 1").fetchone()
        if meta is None:
            return None

        if str(meta["store_id"]) != self.store_id:
            raise ValueError(
                f"Edge ledger '{self.db_path}' belongs to store '{meta['store_id']}', "
                f"not '{self.store_id}'"
            )

        try:
            current_date = date.fromisoformat(str(meta["current_date"]))
            product_rows = conn.execute(
                "SELECT * FROM product_state ORDER BY product_id ASC"
            ).fetchall()
            products = [
                ProductSnapshot(
                    product_id=str(r["product_id"]),
                    on_hand=int(r["on_hand"]),
                    units_lost_today=int(r["units_lost_today"]),
                    units_sold_total=int(r["units_sold_total"]),
                    units_lost_total=int(r["units_lost_total"]),
                    stockout_days=int(r["stockout_days"]),
                    recent_sales=[float(v) for v in json.loads(r["recent_sales_json"])],
                    censored_days=[bool(c) for c in json.loads(r["censored_days_json"])],
                )
                for r in product_rows
            ]

            shipment_rows = conn.execute(
                "SELECT arrival_day, product_id, quantity, source, reference "
                "FROM shipments ORDER BY shipment_id ASC"
            ).fetchall()
            shipments = [
                Shipment(
                    arrival_day=int(r["arrival_day"]),
                    product_id=str(r["product_id"]),
                    quantity=int(r["quantity"]),
                    source=str(r["source"]),
                    reference=str(r["reference"]),
                )
                for r in shipment_rows
            ]
        except (ValueError, TypeError, json.JSONDecodeError, sqlite3.DatabaseError) as exc:
            raise LedgerCorruptionError(
                f"Edge ledger '{self.db_path}' contains invalid state data: {exc}"
            ) from exc

        found_ids = {p.product_id for p in products}
        missing = sorted(set(expected_product_ids) - found_ids)
        if missing:
            raise LedgerCorruptionError(
                f"Edge ledger '{self.db_path}' is missing product_state row(s): {missing}"
            )

        inventory = InventorySnapshot(
            store_id=str(meta["store_id"]),
            sim_day=int(meta["sim_day"]),
            current_date=current_date,
            holding_cost_accrued=float(meta["holding_cost_accrued"]),
            products=products,
            shipments=shipments,
        )
        counters = EdgeCounters(
            transfers_in=int(meta["transfers_in"]),
            transfers_out=int(meta["transfers_out"]),
            units_in=int(meta["units_in"]),
            units_out=int(meta["units_out"]),
            offline_ticks=int(meta["offline_ticks"]),
            last_synced_day=int(meta["last_synced_day"]),
        )
        return StoredEdgeState(inventory=inventory, counters=counters)

    def save_tick_state(
        self,
        snapshot: InventorySnapshot,
        counters: EdgeCounters,
        *,
        enqueue_outbox: Sequence[OutboxItem] = (),
        local_alerts: Optional[List[Dict[str, object]]] = None,
    ) -> None:
        """Atomically persist a completed local tick plus outbox items and alerts."""
        if snapshot.store_id != self.store_id:
            raise ValueError(
                f"Cannot save store '{snapshot.store_id}' into ledger for '{self.store_id}'"
            )
        now_iso = utc_now().isoformat()
        with self._transaction() as tx:
            self._write_inventory_rows(tx, snapshot, counters, now_iso)
            self._insert_outbox_items(tx, enqueue_outbox, now_iso)
            if local_alerts is not None:
                tx.execute(
                    """
                    INSERT INTO local_alerts (id, sim_day, alerts_json, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        sim_day = excluded.sim_day,
                        alerts_json = excluded.alerts_json,
                        updated_at = excluded.updated_at
                    """,
                    (int(snapshot.sim_day), json.dumps(local_alerts), now_iso),
                )

    def has_applied_transfer(self, transfer_id: str) -> bool:
        row = self._require_conn().execute(
            "SELECT 1 FROM applied_transfers WHERE transfer_id = ?",
            (transfer_id,),
        ).fetchone()
        return row is not None

    def record_transfer_and_state(
        self,
        transfer: AppliedTransferRecord,
        snapshot: InventorySnapshot,
        counters: EdgeCounters,
        *,
        enqueue_outbox: Sequence[OutboxItem] = (),
    ) -> bool:
        """
        Atomically record a transfer ID, updated local inventory, and optional outbox items.

        Returns ``False`` without modifying inventory tables or enqueuing outbox
        items if ``transfer_id`` was already applied (idempotent replay protection).
        """
        if snapshot.store_id != self.store_id:
            raise ValueError(
                f"Cannot save store '{snapshot.store_id}' into ledger for '{self.store_id}'"
            )
        now_iso = utc_now().isoformat()
        with self._transaction() as tx:
            cur = tx.execute(
                """
                INSERT OR IGNORE INTO applied_transfers (
                    transfer_id, direction, product_id, recommended_qty,
                    actual_qty, applied_day, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transfer.transfer_id,
                    transfer.direction,
                    transfer.product_id,
                    int(transfer.recommended_qty),
                    int(transfer.actual_qty),
                    int(transfer.applied_day),
                    now_iso,
                ),
            )
            if cur.rowcount == 0:
                return False
            self._write_inventory_rows(tx, snapshot, counters, now_iso)
            self._insert_outbox_items(tx, enqueue_outbox, now_iso)
            return True

    def record_sync_outcome(
        self,
        sim_day: int,
        offline_ticks: int,
        *,
        synced: bool,
        enqueue_sales: Optional[OutboxItem] = None,
    ) -> None:
        """Persist sync status and optionally enqueue an offline sales batch."""
        now_iso = utc_now().isoformat()
        with self._transaction() as tx:
            if synced:
                tx.execute(
                    """
                    UPDATE edge_meta
                    SET offline_ticks = ?,
                        last_synced_day = MAX(last_synced_day, ?),
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (int(offline_ticks), int(sim_day), now_iso),
                )
            else:
                tx.execute(
                    """
                    UPDATE edge_meta
                    SET offline_ticks = ?,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (int(offline_ticks), now_iso),
                )
            if enqueue_sales is not None:
                self._insert_outbox_items(tx, (enqueue_sales,), now_iso)

    @staticmethod
    def _row_to_outbox(row: sqlite3.Row) -> OutboxRow:
        return OutboxRow(
            event_id=int(row["event_id"]),
            dedupe_key=str(row["dedupe_key"]),
            kind=str(row["kind"]),
            payload=json.loads(row["payload_json"]),
            sim_day=int(row["sim_day"]),
            attempts=int(row["attempts"]),
            last_error=str(row["last_error"]),
            created_at=str(row["created_at"]),
            failure_class=str(row["failure_class"] or ""),
            next_attempt_at=(
                str(row["next_attempt_at"])
                if row["next_attempt_at"] is not None
                else None
            ),
            quarantined_at=(
                str(row["quarantined_at"])
                if row["quarantined_at"] is not None
                else None
            ),
        )

    def pending_outbox(
        self,
        limit: int = 50,
        *,
        now: Optional[datetime] = None,
    ) -> List[OutboxRow]:
        now_iso = _format_utc_iso(now if now is not None else utc_now())
        rows = self._require_conn().execute(
            """
            SELECT event_id, dedupe_key, kind, payload_json, sim_day,
                   attempts, last_error, created_at,
                   failure_class, next_attempt_at, quarantined_at
            FROM outbox_events
            WHERE quarantined_at IS NULL
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
            ORDER BY event_id ASC
            LIMIT ?
            """,
            (now_iso, max(1, int(limit))),
        ).fetchall()
        return [self._row_to_outbox(r) for r in rows]

    def quarantined_outbox(self, limit: int = 50) -> List[OutboxRow]:
        """Inspect durably quarantined outbox events without mutating them."""
        rows = self._require_conn().execute(
            """
            SELECT event_id, dedupe_key, kind, payload_json, sim_day,
                   attempts, last_error, created_at,
                   failure_class, next_attempt_at, quarantined_at
            FROM outbox_events
            WHERE quarantined_at IS NOT NULL
            ORDER BY event_id ASC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [self._row_to_outbox(r) for r in rows]

    def requeue_outbox_event(self, event_id: int) -> bool:
        """Explicitly move one quarantined event back to eligible state without altering identity."""
        with self._transaction() as tx:
            cur = tx.execute(
                """
                UPDATE outbox_events
                SET quarantined_at = NULL,
                    next_attempt_at = NULL,
                    attempts = 0,
                    failure_class = '',
                    last_error = ''
                WHERE event_id = ?
                  AND quarantined_at IS NOT NULL
                """,
                (int(event_id),),
            )
            return cur.rowcount > 0

    def mark_outbox_sent(self, event_id: int) -> None:
        with self._transaction() as tx:
            tx.execute("DELETE FROM outbox_events WHERE event_id = ?", (int(event_id),))

    def mark_outbox_failed(
        self,
        event_id: int,
        error: str,
        *,
        failure_class: str = "",
        next_attempt_at: Optional[datetime] = None,
        quarantine: bool = False,
        now: Optional[datetime] = None,
    ) -> bool:
        safe_error = redact_sensitive_text(str(error))[:240]
        safe_class = str(failure_class).strip()[:64]
        quarantined_iso = _format_utc_iso(now if now is not None else utc_now()) if quarantine else None
        next_iso = (
            _format_utc_iso(next_attempt_at)
            if (not quarantine and next_attempt_at is not None)
            else None
        )
        with self._transaction() as tx:
            cur = tx.execute(
                """
                UPDATE outbox_events
                SET attempts = attempts + 1,
                    last_error = ?,
                    failure_class = ?,
                    next_attempt_at = ?,
                    quarantined_at = ?
                WHERE event_id = ?
                """,
                (safe_error, safe_class, next_iso, quarantined_iso, int(event_id)),
            )
            return bool(quarantine and cur.rowcount > 0)

    def load_local_alerts(self) -> List[Dict[str, object]]:
        row = self._require_conn().execute(
            "SELECT alerts_json FROM local_alerts WHERE id = 1"
        ).fetchone()
        if row is None:
            return []
        return list(json.loads(row["alerts_json"]))

    def schema_version(self) -> int:
        return int(self._require_conn().execute("PRAGMA user_version").fetchone()[0])

    def reset(self) -> None:
        """Explicitly wipe all persisted state (only for --reset-ledger or tests)."""
        with self._transaction() as tx:
            for table in (
                "outbox_events",
                "applied_transfers",
                "shipments",
                "product_state",
                "local_alerts",
                "edge_meta",
            ):
                tx.execute(f"DELETE FROM {table}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __enter__(self) -> "EdgeLedgerStore":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()
