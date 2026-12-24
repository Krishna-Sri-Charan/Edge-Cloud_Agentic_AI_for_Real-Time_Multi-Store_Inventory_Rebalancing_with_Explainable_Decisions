"""Fast deterministic unit tests for Phase 12A soak harness helpers and PS1 syntax."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from common.config import ROOT_DIR


def _load_soak_module() -> Any:
    path = ROOT_DIR / "scripts" / "run_soak_test.py"
    spec = importlib.util.spec_from_file_location("run_soak_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_validate_json_log_lines_and_secret_scan(tmp_path: Path) -> None:
    mod = _load_soak_module()
    log_file = tmp_path / "cloud.log"
    log_file.write_text(
        "\n".join(
            [
                json.dumps({"level": "INFO", "event": "http_request"}),
                "",
                "not-json-line",
                json.dumps(["a", "list", "not", "dict"]),
            ]
        ),
        encoding="utf-8",
    )
    total, invalid = mod.validate_json_log_lines(log_file)
    assert total == 3
    assert invalid == 2

    assert mod.scan_text_for_secrets("clean log output", ["super-secret-123"]) == 0
    assert mod.scan_text_for_secrets("oops super-secret-123 leaked twice super-secret-123", ["super-secret-123"]) == 2


def test_evaluate_soak_thresholds_pass_and_individual_failures() -> None:
    mod = _load_soak_module()
    good = {
        "unhandled_errors": 0,
        "http_500_count": 0,
        "secret_leaks": 0,
        "duplicate_applied_transfers": 0,
        "outbox_queued_during_outage": True,
        "outbox_drained_after_recovery": True,
        "pending_outbox_events": 0,
        "stale_detected": True,
        "s1_resumed_without_reset": True,
        "request_id_echoed_in_logs": True,
        "sqlite_integrity_ok": True,
        "invalid_json_log_lines": 0,
        "double_approval_outcomes": [200, 409],
        "max_edge_db_bytes": 128_000,
    }
    passed, failures = mod.evaluate_soak_thresholds(good)
    assert passed is True
    assert failures == []

    cases = [
        ("secret_leaks", 1),
        ("duplicate_applied_transfers", 1),
        ("outbox_queued_during_outage", False),
        ("outbox_drained_after_recovery", False),
        ("pending_outbox_events", 2),
        ("double_approval_outcomes", [200, 200]),
        ("s1_resumed_without_reset", False),
        ("invalid_json_log_lines", 1),
        ("max_edge_db_bytes", 5 * 1024 * 1024),
        ("sqlite_integrity_ok", False),
        ("stale_detected", False),
        ("request_id_echoed_in_logs", False),
    ]
    for key, bad_val in cases:
        bad = dict(good)
        bad[key] = bad_val
        ok, msgs = mod.evaluate_soak_thresholds(bad)
        assert ok is False
        assert any(key in m for m in msgs)

    missing_drain = dict(good)
    missing_drain.pop("outbox_drained_after_recovery")
    ok, msgs = mod.evaluate_soak_thresholds(missing_drain)
    assert ok is False
    assert any("outbox_drained_after_recovery" in m for m in msgs)


def test_local_demo_powershell_syntax_valid() -> None:
    ps_exe = shutil.which("powershell") or shutil.which("pwsh")
    if ps_exe is None:
        pytest.skip("PowerShell not installed on this runner")
    script = ROOT_DIR / "scripts" / "run_local_demo.ps1"
    check_cmd = (
        "$errs=$null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script}',[ref]$null,[ref]$errs); "
        "if($errs){$errs | ForEach-Object {Write-Error $_.Message}; exit 1}"
    )
    proc = subprocess.run([ps_exe, "-NoProfile", "-Command", check_cmd], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
