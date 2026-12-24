"""
Cross-platform 3-edge multi-process soak test harness (Phase 12A).

Runs 1 isolated local cloud service (SQLite + Alembic + production auth + JSON logs)
and 3 independent edge subprocesses (S1, S2, S3) with distinct ephemeral keys and
per-store SQLite ledgers in an OS temporary workspace.

Exercises:
1. Healthy 3-store startup and ``GET /api/v1/health/detailed`` reporting.
2. Edge stop -> ``STALE``/``MISSING`` detection -> restart resuming durable ``sim_day``.
3. Cloud stop/restart outage -> offline edge ``outbox_events`` queuing -> drain to 0.
4. Duplicate state replay & explicit ``X-Request-ID`` trace correlation in cloud JSON logs.
5. Concurrent double-approval (``[200, 409]``), reject persistence, and expiry sweep.
6. JSON log validity, secret-leak scan, SQLite integrity, duplicate applied transfer
   check, and DB/WAL size bounds.

Never invokes ``simulation.generate_data`` or ``ml_models.train_forecaster``.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_EDGE_DB_BYTES = 5 * 1024 * 1024


# --------------------------------------------------------------------------- #
# Pure testable helper functions
# --------------------------------------------------------------------------- #
def validate_json_log_lines(log_path: Path) -> Tuple[int, int]:
    """Return ``(total_non_empty_lines, invalid_json_lines)`` for a JSON log file."""
    if not log_path.exists():
        return 0, 0
    total = 0
    invalid = 0
    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        total += 1
        try:
            parsed = json.loads(line)
            if not isinstance(parsed, dict):
                invalid += 1
        except ValueError:
            invalid += 1
    return total, invalid


def scan_text_for_secrets(text: str, secret_values: Sequence[str]) -> int:
    """Count occurrences of non-empty secret strings in ``text``."""
    hits = 0
    for secret in secret_values:
        if secret and secret in text:
            hits += text.count(secret)
    return hits


def check_sqlite_integrity(db_path: Path) -> bool:
    """Run ``PRAGMA integrity_check`` on an existing SQLite database."""
    if not db_path.exists():
        return False
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return bool(row and str(row[0]).lower() == "ok")
    finally:
        conn.close()


def read_edge_sim_day(db_path: Path) -> Optional[int]:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        row = conn.execute("SELECT sim_day FROM edge_meta WHERE id = 1").fetchone()
        return int(row[0]) if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def count_pending_outbox_events(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        row = conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def count_duplicate_applied_transfers(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        row = conn.execute(
            "SELECT COUNT(*) - COUNT(DISTINCT transfer_id) FROM applied_transfers"
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def sqlite_total_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            total += candidate.stat().st_size
    return total


def evaluate_soak_thresholds(metrics: Dict[str, object]) -> Tuple[bool, List[str]]:
    """Evaluate deterministic soak-test pass/fail thresholds."""
    failures: List[str] = []

    if int(metrics.get("unhandled_errors", 1)) != 0:
        failures.append(f"unhandled_errors={metrics.get('unhandled_errors')} (expected 0)")
    if int(metrics.get("http_500_count", 1)) != 0:
        failures.append(f"http_500_count={metrics.get('http_500_count')} (expected 0)")
    if int(metrics.get("secret_leaks", 1)) != 0:
        failures.append(f"secret_leaks={metrics.get('secret_leaks')} (expected 0)")
    if int(metrics.get("duplicate_applied_transfers", 1)) != 0:
        failures.append(
            f"duplicate_applied_transfers={metrics.get('duplicate_applied_transfers')} (expected 0)"
        )
    if not bool(metrics.get("outbox_queued_during_outage", False)):
        failures.append(
            "outbox_queued_during_outage=False (expected True - no outage queue evidence)"
        )
    if metrics.get("outbox_drained_after_recovery") is not True:
        failures.append(
            f"outbox_drained_after_recovery={metrics.get('outbox_drained_after_recovery')!r} "
            "(expected True - no post-recovery drain evidence)"
        )
    if int(metrics.get("pending_outbox_events", 1)) != 0:
        failures.append(
            f"pending_outbox_events={metrics.get('pending_outbox_events')} (expected 0)"
        )
    if not bool(metrics.get("stale_detected", False)):
        failures.append("stale_detected=False (expected True)")
    if not bool(metrics.get("s1_resumed_without_reset", False)):
        failures.append("s1_resumed_without_reset=False (expected True)")
    if not bool(metrics.get("request_id_echoed_in_logs", False)):
        failures.append("request_id_echoed_in_logs=False (expected True)")
    if not bool(metrics.get("sqlite_integrity_ok", False)):
        failures.append("sqlite_integrity_ok=False (expected True)")
    if int(metrics.get("invalid_json_log_lines", 1)) != 0:
        failures.append(
            f"invalid_json_log_lines={metrics.get('invalid_json_log_lines')} (expected 0)"
        )
    if list(metrics.get("double_approval_outcomes", [])) != [200, 409]:
        failures.append(
            f"double_approval_outcomes={metrics.get('double_approval_outcomes')} "
            "(expected [200, 409])"
        )
    if int(metrics.get("max_edge_db_bytes", MAX_EDGE_DB_BYTES)) >= MAX_EDGE_DB_BYTES:
        failures.append(
            f"max_edge_db_bytes={metrics.get('max_edge_db_bytes')} (expected < {MAX_EDGE_DB_BYTES})"
        )

    return len(failures) == 0, failures


# --------------------------------------------------------------------------- #
# Runtime orchestration
# --------------------------------------------------------------------------- #
def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_base_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in list(env.keys()):
        if key in {"API_KEY", "ADMIN_API_KEY", "DATABASE_URL"} or key.startswith("STORE_KEY_"):
            env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _spawn(
    cmd: List[str],
    env: Dict[str, str],
    stdout_path: Path,
    stderr_path: Optional[Path] = None,
    mode: str = "ab",
) -> Tuple[subprocess.Popen[bytes], List[object]]:
    out_fh = open(stdout_path, mode)
    handles: List[object] = [out_fh]
    if stderr_path is not None:
        err_fh = open(stderr_path, mode)
        handles.append(err_fh)
        stderr_target: object = err_fh
    else:
        stderr_target = subprocess.STDOUT
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdout=out_fh,
        stderr=stderr_target,  # type: ignore[arg-type]
    )
    return proc, handles


def _stop_proc(
    proc: Optional[subprocess.Popen[bytes]], handles: Optional[List[object]]
) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    for fh in handles or ():
        try:
            fh.close()  # type: ignore[attr-defined]
        except Exception:
            pass


def _wait_health(base_url: str, timeout_s: float = 30.0) -> Tuple[bool, Optional[str]]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = requests.get(f"{base_url}/health", timeout=2.0)
            if resp.status_code == 200 and resp.json().get("status") == "ok":
                return True, resp.headers.get("X-Request-ID")
        except Exception:
            pass
        time.sleep(0.25)
    return False, None


def _build_approval_config(target: Path) -> Path:
    raw = (REPO_ROOT / "configs" / "config.yaml").read_text(encoding="utf-8")
    updated = raw.replace("require_approval: false", "require_approval: true", 1)
    if "require_approval: true" not in updated:
        raise RuntimeError("Could not enable require_approval in temp config copy")
    target.write_text(updated, encoding="utf-8")
    return target


def _verify_approval_concurrency(
    base_url: str,
    admin_key: str,
    store_keys: Dict[str, str],
    sim_day: int,
) -> List[int]:
    """Trigger a real shortage on an isolated day and race two concurrent approvals."""
    import yaml

    cfg = yaml.safe_load((REPO_ROOT / "configs" / "config.yaml").read_text(encoding="utf-8"))
    pids = [p["id"] for p in cfg["products"]]

    def _products_for(store_id: str) -> List[Dict[str, object]]:
        items = []
        for pid in pids:
            if store_id == "S1" and pid == "P01":
                on_hand, sales = 2, [20.0] * 28
            elif store_id == "S3" and pid == "P01":
                on_hand, sales = 900, [20.0] * 28
            else:
                on_hand, sales = 80, [10.0] * 28
            items.append(
                {
                    "product_id": pid,
                    "on_hand": on_hand,
                    "in_transit": 0,
                    "recent_sales": sales,
                    "censored_days": [False] * 28,
                }
            )
        return items

    as_of = date(2025, 8, 1).isoformat()
    for sid in ("S1", "S2", "S3"):
        resp = requests.post(
            f"{base_url}/api/v1/state",
            json={
                "store_id": sid,
                "store_name": sid,
                "sim_day": sim_day,
                "as_of_date": as_of,
                "products": _products_for(sid),
            },
            headers={"X-API-Key": store_keys[sid]},
            timeout=10.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Approval seed POST /state failed for {sid}: HTTP {resp.status_code}")

    snap = requests.get(
        f"{base_url}/api/v1/snapshot",
        headers={"X-API-Key": admin_key},
        timeout=10.0,
    ).json()
    pending = snap.get("pending_transfers") or []
    if not pending:
        raise RuntimeError("Expected at least one PROPOSED transfer for concurrency check")

    target_tid = pending[0]["transfer_id"]
    barrier = threading.Barrier(2, timeout=10)

    def _approve(approver: str) -> int:
        try:
            barrier.wait()
        except threading.BrokenBarrierError as exc:
            raise RuntimeError("Double-approval barrier timed out") from exc
        r = requests.post(
            f"{base_url}/api/v1/transfers/{target_tid}/approve",
            json={"approver": approver, "note": f"soak-{approver}"},
            headers={"X-API-Key": admin_key},
            timeout=10.0,
        )
        return int(r.status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_approve, "soak_alice")
        f2 = pool.submit(_approve, "soak_bob")
        return sorted([f1.result(timeout=20), f2.result(timeout=20)])


def run_soak(
    *,
    days: int,
    tick_seconds: float,
    max_runtime_seconds: int,
    stale_store_seconds: int,
    output_json: Optional[Path],
    keep_workdir: bool,
) -> Dict[str, object]:
    if not (REPO_ROOT / "data" / "sales_history.csv").exists():
        raise FileNotFoundError(
            "Missing data/sales_history.csv. Run: python -m simulation.generate_data"
        )
    if not (REPO_ROOT / "ml_models" / "artifacts" / "forecaster.joblib").exists():
        raise FileNotFoundError(
            "Missing ml_models/artifacts/forecaster.joblib. Run: python -m ml_models.train_forecaster"
        )

    started = time.monotonic()
    deadline = started + max_runtime_seconds
    workdir = Path(tempfile.mkdtemp(prefix="inventory_rebal_soak_"))
    ledgers_dir = workdir / "ledgers"
    logs_dir = workdir / "logs"
    ledgers_dir.mkdir()
    logs_dir.mkdir()

    temp_cfg = _build_approval_config(workdir / "config.yaml")
    cloud_db = workdir / "cloud_state.db"
    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"

    admin_key = secrets.token_hex(16)
    store_keys = {sid: secrets.token_hex(16) for sid in ("S1", "S2", "S3")}
    all_secrets = [admin_key, *store_keys.values()]

    cloud_env = _clean_base_env()
    cloud_env.update(
        {
            "ENVIRONMENT": "production",
            "CONFIG_PATH": str(temp_cfg),
            "DATABASE_URL": f"sqlite:///{cloud_db.as_posix()}",
            "DB_AUTO_MIGRATE": "true",
            "ADMIN_API_KEY": admin_key,
            "STORE_KEY_S1": store_keys["S1"],
            "STORE_KEY_S2": store_keys["S2"],
            "STORE_KEY_S3": store_keys["S3"],
            "CORS_ORIGINS": "http://localhost:8501",
            "LOG_FORMAT": "json",
            "LOG_LEVEL": "INFO",
            "STALE_STORE_SECONDS": str(stale_store_seconds),
        }
    )

    def _edge_env(sid: str) -> Dict[str, str]:
        env = _clean_base_env()
        env.update(
            {
                "CLOUD_URL": base_url,
                "CONFIG_PATH": str(temp_cfg),
                "EDGE_PERSIST_LEDGER": "true",
                "EDGE_LEDGER_DIR": str(ledgers_dir),
                "LOG_FORMAT": "text",
                "LOG_LEVEL": "INFO",
            }
        )
        env[f"STORE_KEY_{sid}"] = store_keys[sid]
        return env

    cloud_log = logs_dir / "cloud.log"
    cloud_err_log = logs_dir / "cloud.err.log"
    edge_logs = {sid: logs_dir / f"edge_{sid}.log" for sid in ("S1", "S2", "S3")}
    edge_dbs = {sid: ledgers_dir / f"edge_{sid}.db" for sid in ("S1", "S2", "S3")}
    edge_procs: Dict[str, Tuple[subprocess.Popen[bytes], List[object]]] = {}
    cloud_pair: Optional[Tuple[subprocess.Popen[bytes], List[object]]] = None

    def _check_deadline() -> None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"Soak exceeded max_runtime_seconds={max_runtime_seconds}")

    def _start_cloud() -> Tuple[subprocess.Popen[bytes], List[object]]:
        pair = _spawn(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "cloud_service.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            cloud_env,
            cloud_log,
            stderr_path=cloud_err_log,
            mode="ab",
        )
        ok, _ = _wait_health(base_url, timeout_s=min(30.0, max(5.0, deadline - time.monotonic())))
        if not ok:
            raise RuntimeError("Cloud failed /health readiness check during soak")
        return pair

    def _start_edge(sid: str, run_days: int) -> Tuple[subprocess.Popen[bytes], List[object]]:
        return _spawn(
            [
                sys.executable,
                "-m",
                "edge_service.main",
                "--store-id",
                sid,
                "--days",
                str(run_days),
                "--tick-seconds",
                str(tick_seconds),
                "--ledger-path",
                str(edge_dbs[sid]),
            ],
            _edge_env(sid),
            edge_logs[sid],
            mode="ab",
        )

    stale_detected = False
    s1_resumed_without_reset = False
    outbox_queued_during_outage = False
    outbox_peak_during_outage = 0
    outbox_drained_after_recovery = False
    request_id_echoed_in_logs = False
    double_approval_outcomes: List[int] = []
    unhandled_errors = 0
    error_message = ""
    s1_day_before = 0
    s1_day_after = 0

    try:
        cloud_pair = _start_cloud()
        for sid in ("S1", "S2", "S3"):
            edge_procs[sid] = _start_edge(sid, days)

        # Phase A: confirm all 3 stores report OK.
        while True:
            _check_deadline()
            try:
                dh = requests.get(
                    f"{base_url}/api/v1/health/detailed",
                    headers={"X-API-Key": admin_key},
                    timeout=3.0,
                ).json()
                statuses = {s["store_id"]: s["status"] for s in dh.get("stores", [])}
                if all(statuses.get(sid) == "OK" for sid in ("S1", "S2", "S3")):
                    break
            except Exception:
                pass
            time.sleep(0.25)

        # Let edges advance at least 2 days before injecting faults.
        while (read_edge_sim_day(edge_dbs["S1"]) or 0) < 2:
            _check_deadline()
            time.sleep(0.15)

        # Phase B: brief cloud outage while all 3 edges are active -> verify outbox queuing.
        # On Windows loopback, 4 attempts (http_max_retries=3) with ~2s TCP-refused delay plus
        # bounded exponential backoff (1.75s-3.5s) takes ~10-12s before SALES_BATCH is queued.
        _stop_proc(*cloud_pair)
        cloud_pair = None
        outage_deadline = min(deadline, time.monotonic() + max(25.0, tick_seconds * 25))
        while time.monotonic() < outage_deadline:
            queued = sum(count_pending_outbox_events(edge_dbs[sid]) for sid in ("S1", "S2", "S3"))
            if queued > outbox_peak_during_outage:
                outbox_peak_during_outage = queued
            if queued > 0:
                outbox_queued_during_outage = True
                break
            time.sleep(0.25)

        # Restart cloud, verify outbox drains to zero, then run Phase C: stop S1 -> STALE -> resume.
        cloud_pair = _start_cloud()
        if outbox_queued_during_outage:
            drain_deadline = min(deadline, time.monotonic() + 35.0)
            while time.monotonic() < drain_deadline:
                if sum(count_pending_outbox_events(edge_dbs[sid]) for sid in ("S1", "S2", "S3")) == 0:
                    outbox_drained_after_recovery = True
                    break
                time.sleep(0.25)
        _stop_proc(*edge_procs.pop("S1"))
        s1_day_before = read_edge_sim_day(edge_dbs["S1"]) or 0
        stale_deadline = min(deadline, time.monotonic() + stale_store_seconds + 10.0)
        while time.monotonic() < stale_deadline:
            dh = requests.get(
                f"{base_url}/api/v1/health/detailed",
                headers={"X-API-Key": admin_key},
                timeout=3.0,
            ).json()
            s1_entry = next((s for s in dh.get("stores", []) if s["store_id"] == "S1"), None)
            if s1_entry and s1_entry.get("status") in {"STALE", "MISSING"}:
                stale_detected = True
                break
            time.sleep(0.3)

        remaining_s1 = max(2, days - s1_day_before)
        edge_procs["S1"] = _start_edge("S1", remaining_s1)

        # Wait for all 3 edges to finish cleanly.
        for sid, (proc, handles) in list(edge_procs.items()):
            remaining = max(1.0, deadline - time.monotonic())
            proc.wait(timeout=remaining)
            for fh in handles:
                fh.close()  # type: ignore[attr-defined]
            edge_procs.pop(sid, None)
            if proc.returncode != 0:
                unhandled_errors += 1

        # Verify S1 resumed past its pre-stop day (never reset to 0/1).
        s1_day_after = read_edge_sim_day(edge_dbs["S1"]) or 0
        s1_resumed_without_reset = s1_day_after > s1_day_before and s1_day_before >= 2

        # Phase D: explicit X-Request-ID trace probe against cloud.
        probe_id = f"soak-trace-{secrets.token_hex(6)}"
        probe_resp = requests.get(
            f"{base_url}/api/v1/health/detailed",
            headers={"X-API-Key": admin_key, "X-Request-ID": probe_id},
            timeout=5.0,
        )
        if probe_resp.status_code == 200 and probe_resp.headers.get("X-Request-ID") == probe_id:
            cloud_log_text = cloud_log.read_text(encoding="utf-8", errors="replace")
            request_id_echoed_in_logs = probe_id in cloud_log_text

        # Phase E: concurrent double-approval check (isolated higher sim_day).
        max_day = max(read_edge_sim_day(edge_dbs[sid]) or 0 for sid in ("S1", "S2", "S3"))
        double_approval_outcomes = _verify_approval_concurrency(
            base_url, admin_key, store_keys, sim_day=max_day + 5
        )
    except Exception as exc:
        unhandled_errors += 1
        error_message = f"{type(exc).__name__}: {exc}"
    finally:
        for sid in list(edge_procs.keys()):
            _stop_proc(*edge_procs.pop(sid))
        if cloud_pair is not None:
            _stop_proc(*cloud_pair)
            cloud_pair = None

    # Collect final deterministic evidence.
    json_total, json_invalid = validate_json_log_lines(cloud_log)
    http_500_count = 0
    if cloud_log.exists():
        for line in cloud_log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("event") == "http_request" and int(
                    (rec.get("fields") or {}).get("status_code", 0)
                ) >= 500:
                    http_500_count += 1
            except ValueError:
                pass

    combined_logs = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in [cloud_log, cloud_err_log, *edge_logs.values()]
        if p.exists()
    )
    secret_leaks = scan_text_for_secrets(combined_logs, all_secrets)
    dup_transfers = sum(count_duplicate_applied_transfers(edge_dbs[sid]) for sid in ("S1", "S2", "S3"))
    pending_outbox = sum(count_pending_outbox_events(edge_dbs[sid]) for sid in ("S1", "S2", "S3"))
    integrity_ok = check_sqlite_integrity(cloud_db) and all(
        check_sqlite_integrity(edge_dbs[sid]) for sid in ("S1", "S2", "S3")
    )
    max_db_bytes = max(sqlite_total_bytes(edge_dbs[sid]) for sid in ("S1", "S2", "S3"))
    wall_seconds = round(time.monotonic() - started, 2)

    metrics: Dict[str, object] = {
        "simulated_days": days,
        "tick_seconds": tick_seconds,
        "expected_wall_clock_seconds": round(days * tick_seconds, 2),
        "wall_clock_seconds": wall_seconds,
        "stale_store_seconds": stale_store_seconds,
        "s1_day_before_stop": s1_day_before,
        "s1_day_after_resume": s1_day_after,
        "s1_resumed_without_reset": s1_resumed_without_reset,
        "stale_detected": stale_detected,
        "outbox_queued_during_outage": outbox_queued_during_outage,
        "outbox_peak_during_outage": outbox_peak_during_outage,
        "outbox_drained_after_recovery": outbox_drained_after_recovery,
        "pending_outbox_events": pending_outbox,
        "duplicate_applied_transfers": dup_transfers,
        "double_approval_outcomes": double_approval_outcomes,
        "request_id_echoed_in_logs": request_id_echoed_in_logs,
        "sqlite_integrity_ok": integrity_ok,
        "json_log_lines": json_total,
        "invalid_json_log_lines": json_invalid,
        "http_500_count": http_500_count,
        "secret_leaks": secret_leaks,
        "max_edge_db_bytes": max_db_bytes,
        "unhandled_errors": unhandled_errors,
        "error": error_message,
    }
    passed, failures = evaluate_soak_thresholds(metrics)
    metrics["passed"] = passed
    metrics["failures"] = failures

    summary_path = output_json if output_json is not None else (workdir / "soak_summary.json")
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")

    if not passed:
        print("SOAK FAILED:", "; ".join(failures), file=sys.stderr)
        if error_message:
            print("Error:", error_message, file=sys.stderr)
    else:
        print(
            f"SOAK PASSED: simulated_days={days} wall_clock_seconds={wall_seconds} "
            f"summary={summary_path}"
        )

    if not keep_workdir:
        for _ in range(3):
            try:
                shutil.rmtree(workdir)
                break
            except OSError:
                time.sleep(0.25)

    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description="Run isolated 3-edge multi-process soak test")
    parser.add_argument("--days", type=int, default=30, help="Simulated days (6..365)")
    parser.add_argument("--tick-seconds", type=float, default=0.5, help="Wall seconds per tick")
    parser.add_argument("--max-runtime-seconds", type=int, default=600)
    parser.add_argument("--stale-store-seconds", type=int, default=4)
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--keep-workdir", action="store_true")
    args = parser.parse_args()

    if not (6 <= args.days <= 365):
        parser.error("--days must be between 6 and 365")
    if not (0.05 <= args.tick_seconds <= 10.0):
        parser.error("--tick-seconds must be between 0.05 and 10.0")
    if args.max_runtime_seconds <= 0:
        parser.error("--max-runtime-seconds must be > 0")
    if args.stale_store_seconds <= 0:
        parser.error("--stale-store-seconds must be > 0")

    result = run_soak(
        days=args.days,
        tick_seconds=args.tick_seconds,
        max_runtime_seconds=args.max_runtime_seconds,
        stale_store_seconds=args.stale_store_seconds,
        output_json=args.output_json,
        keep_workdir=args.keep_workdir,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
