"""Unit tests for Phase 14D-3 edge startup safety, reset guards, and dotenv isolation."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import requests

import common.config as common_config
import edge_service.main as edge_main
from edge_service.ledger_store import (
    _SCHEMA_V1_STATEMENTS,
    EdgeLedgerStore,
    SCHEMA_VERSION,
)
from edge_service.main import EdgeNode


class _NoNetworkSession(requests.Session):
    """Fail immediately if any outbound HTTP request is attempted."""

    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    def request(self, *args, **kwargs):  # type: ignore[override]
        self.attempts += 1
        raise AssertionError(f"Unexpected HTTP request: {args!r}")

    def send(self, *args, **kwargs):  # type: ignore[override]
        self.attempts += 1
        raise AssertionError(f"Unexpected HTTP send: {args!r}")


def _seed_v1_ledger(db: Path, store_id: str = "S1") -> None:
    conn = sqlite3.connect(str(db))
    try:
        for stmt in _SCHEMA_V1_STATEMENTS:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            """
            INSERT INTO edge_meta (
                id, store_id, sim_day, current_date, holding_cost_accrued,
                transfers_in, transfers_out, units_in, units_out,
                offline_ticks, last_synced_day, updated_at
            ) VALUES (1, ?, 13, '2025-07-12', 10.0, 1, 1, 20, 15, 0, 13, '2025-07-12T00:00:00+00:00')
            """,
            (store_id,),
        )
        conn.execute(
            """
            INSERT INTO applied_transfers (
                transfer_id, direction, product_id, recommended_qty,
                actual_qty, applied_day, applied_at
            ) VALUES ('TX-KEEP', 'OUT', 'P01', 15, 15, 5, '2025-07-04T00:00:00+00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_v3_ledger_for_store(db: Path, store_id: str, sim_day: int = 13) -> None:
    with EdgeNode(
        store_id,
        cloud_url="http://127.0.0.1:0",
        persist=True,
        ledger_path=db,
        http_session=_NoNetworkSession(),
    ) as node:
        for _ in range(sim_day):
            node.inventory.advance_day()
        node.ledger.save_tick_state(node.inventory.export_snapshot(), node._counters())


# --------------------------------------------------------------------------- #
# 1. CLI safe default startup (--days required & positive)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("extra_args", [[], ["--days", "0"], ["--days", "-2"]])
def test_cli_requires_explicit_positive_days(tmp_path: Path, extra_args: list[str]) -> None:
    db = tmp_path / "edge_S1_never_created.db"
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "edge_service.main",
            "--store-id",
            "S1",
            "--cloud-url",
            "http://127.0.0.1:0",
            "--ledger-path",
            str(db),
            *extra_args,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 2
    assert "--days must be an explicit positive integer" in res.stderr
    assert not db.exists()


def test_cli_runs_with_explicit_positive_days(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_pos.db"
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "edge_service.main",
            "--store-id",
            "S1",
            "--cloud-url",
            "http://127.0.0.1:9",  # unreachable loopback -> offline tick only
            "--ledger-path",
            str(db),
            "--days",
            "1",
            "--tick-seconds",
            "0",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert "FINAL after 1 days" in res.stdout
    with EdgeLedgerStore(db, "S1") as store:
        assert store.schema_version() == SCHEMA_VERSION


# --------------------------------------------------------------------------- #
# 2. Reset protection (CLI + programmatic)
# --------------------------------------------------------------------------- #
def test_cli_reset_ledger_without_confirmation_fails_before_mutation(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_v1_protected.db"
    _seed_v1_ledger(db, "S1")
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "edge_service.main",
            "--store-id",
            "S1",
            "--cloud-url",
            "http://127.0.0.1:0",
            "--ledger-path",
            str(db),
            "--days",
            "1",
            "--reset-ledger",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 2
    assert "--confirm-reset-ledger" in res.stderr

    conn = sqlite3.connect(str(db))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 1
        assert int(conn.execute("SELECT COUNT(*) FROM applied_transfers").fetchone()[0]) == 1
    finally:
        conn.close()


def test_edgenode_reset_without_confirmation_fails_before_open_or_mutation(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_v1_no_confirm.db"
    _seed_v1_ledger(db, "S1")

    with pytest.raises(ValueError, match="confirm_reset_ledger=True"):
        EdgeNode(
            "S1",
            cloud_url="http://127.0.0.1:0",
            persist=True,
            ledger_path=db,
            reset_ledger=True,
            http_session=_NoNetworkSession(),
        )

    conn = sqlite3.connect(str(db))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 1
        assert int(conn.execute("SELECT COUNT(*) FROM applied_transfers").fetchone()[0]) == 1
    finally:
        conn.close()


def test_edgenode_reset_with_confirmation_wipes_disposable_db(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_disposable_reset.db"
    _create_v3_ledger_for_store(db, "S1", sim_day=3)
    with EdgeLedgerStore(db, "S1") as store:
        assert store.exists_state()

    with EdgeNode(
        "S1",
        cloud_url="http://127.0.0.1:0",
        persist=True,
        ledger_path=db,
        reset_ledger=True,
        confirm_reset_ledger=True,
        http_session=_NoNetworkSession(),
    ) as node:
        assert node.resumed_from_ledger is False
        assert node.inventory.sim_day == 0
        assert node.ledger is not None
        assert node.ledger.exists_state() is False


# --------------------------------------------------------------------------- #
# 3. Dotenv isolation & explicit opt-in
# --------------------------------------------------------------------------- #
def test_config_helpers_and_edgenode_do_not_load_dotenv_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def _spy_dotenv() -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(common_config, "load_dotenv_if_present", _spy_dotenv)
    monkeypatch.setattr(edge_main, "load_dotenv_if_present", _spy_dotenv)

    cfg = common_config.load_config()
    assert common_config.cloud_base_url(cfg) == cfg.cloud.base_url.rstrip("/")
    assert common_config.store_api_key("S1") == ""
    assert common_config.edge_persist_ledger(default=True) is True
    assert common_config.edge_ledger_dir(default=str(tmp_path / "ledgers")) == tmp_path / "ledgers"
    assert calls == 0

    session = _NoNetworkSession()
    with EdgeNode(
        "S1",
        cloud_url="http://127.0.0.1:0",
        persist=False,
        http_session=session,
    ) as node:
        assert node.cloud_url == "http://127.0.0.1:0"
        assert "X-API-Key" not in node.session.headers
        assert session.attempts == 0
    assert calls == 0

    # Explicit opt-in invokes load_dotenv_if_present.
    assert common_config.cloud_base_url(cfg, load_dotenv=True) == cfg.cloud.base_url.rstrip("/")
    assert calls == 1
    assert common_config.store_api_key("S1", load_dotenv=True) == ""
    assert calls == 2

    with EdgeNode(
        "S1",
        cloud_url="http://127.0.0.1:0",
        persist=False,
        load_dotenv=True,
        http_session=_NoNetworkSession(),
    ):
        pass
    assert calls == 3


def test_edgenode_explicit_api_key_and_cloud_override_avoid_dotenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_dotenv() -> None:
        raise AssertionError("load_dotenv_if_present must not be called")

    monkeypatch.setattr(common_config, "load_dotenv_if_present", _forbid_dotenv)
    monkeypatch.setattr(edge_main, "load_dotenv_if_present", _forbid_dotenv)
    monkeypatch.setenv("STORE_KEY_S1", "env-s1-secret")

    with EdgeNode(
        "S1",
        cloud_url="http://127.0.0.1:0",
        persist=False,
        api_key="explicit-override-key",
        http_session=_NoNetworkSession(),
    ) as node:
        assert node.cloud_url == "http://127.0.0.1:0"
        assert node.session.headers["X-API-Key"] == "explicit-override-key"


def test_cli_load_dotenv_flag_opts_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def _spy_dotenv() -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(edge_main, "load_dotenv_if_present", _spy_dotenv)
    monkeypatch.setattr(common_config, "load_dotenv_if_present", _spy_dotenv)
    db = tmp_path / "edge_S1_cli_opt_in.db"

    # Without --load-dotenv, invoking main() triggers zero dotenv calls.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "edge_service.main",
            "--store-id",
            "S1",
            "--cloud-url",
            "http://127.0.0.1:9",
            "--ledger-path",
            str(db),
            "--days",
            "1",
            "--tick-seconds",
            "0",
        ],
    )
    with monkeypatch.context() as mp:
        mp.setattr(edge_main.EdgeNode, "run", lambda self, days, tick_seconds: self.close())
        edge_main.main()
    assert calls == 0

    # With --load-dotenv, main() explicitly opts in.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "edge_service.main",
            "--store-id",
            "S1",
            "--cloud-url",
            "http://127.0.0.1:9",
            "--ledger-path",
            str(db),
            "--days",
            "1",
            "--tick-seconds",
            "0",
            "--load-dotenv",
        ],
    )
    with monkeypatch.context() as mp:
        mp.setattr(edge_main.EdgeNode, "run", lambda self, days, tick_seconds: self.close())
        edge_main.main()
    assert calls >= 1


# --------------------------------------------------------------------------- #
# 4. Offline schema-v3 constructor & non-OneDrive ledger directory
# --------------------------------------------------------------------------- #
def test_edgenode_offline_v3_constructor_does_not_mutate_or_send_http(tmp_path: Path) -> None:
    db = tmp_path / "outside_onedrive" / "edge_S2.db"
    _create_v3_ledger_for_store(db, "S2", sim_day=13)
    session = _NoNetworkSession()

    with EdgeNode(
        "S2",
        cloud_url="http://127.0.0.1:0",
        persist=True,
        ledger_path=db,
        reset_ledger=False,
        http_session=session,
    ) as node:
        assert node.resumed_from_ledger is True
        assert node.inventory.sim_day == 13
        assert node.ledger is not None
        assert node.ledger.schema_version() == 3
        assert node.ledger.pending_outbox() == []
        assert node.ledger.quarantined_outbox() == []
        assert session.attempts == 0


def test_edge_ledger_dir_supports_external_non_onedrive_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    external_dir = tmp_path / "non_onedrive_ledgers"
    monkeypatch.setenv("EDGE_LEDGER_DIR", str(external_dir))
    assert common_config.edge_ledger_dir() == external_dir
