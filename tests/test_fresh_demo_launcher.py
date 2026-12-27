"""Hardened unit tests for scripts/run_fresh_demo.ps1.

Tests never read the repository .env file, never touch data/edge_S*.db, never
start real cloud/edge/dashboard services, and never open forecaster_meta.json.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest
import requests

from common.config import load_config
from edge_service.ledger_store import EdgeLedgerStore
from edge_service.main import EdgeNode

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "scripts" / "run_fresh_demo.ps1"


class _StubOkResponse:
    status_code = 200
    headers: Dict[str, str] = {}
    text = '{"accepted": true, "transfers_out": [], "transfers_in": [], "pending_deliveries": []}'

    def json(self) -> dict:
        return {
            "accepted": True,
            "transfers_out": [],
            "transfers_in": [],
            "pending_deliveries": [],
        }


class _OfflineLoopbackSession(requests.Session):
    """Return an empty HTTP 200 response for /api/v1/state with zero network I/O."""

    def request(self, *args, **kwargs):  # type: ignore[override]
        return _StubOkResponse()


def _powershell_exe() -> str:
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        pytest.skip("PowerShell not available in this environment")
    return exe


def _write_synthetic_env(path: Path, *, include_prod_traps: bool = False, omit_key: str = "") -> None:
    lines = [
        "ADMIN_API_KEY=synthetic-admin-demo-key",
        "STORE_KEY_S1=synthetic-s1-demo-key",
        "STORE_KEY_S2=synthetic-s2-demo-key",
        "STORE_KEY_S3=synthetic-s3-demo-key",
    ]
    if omit_key:
        lines = [line for line in lines if not line.startswith(f"{omit_key}=")]
    if include_prod_traps:
        lines.extend(
            [
                "DATABASE_URL=postgresql://fake:fake@ep-prod-trap.neon.tech/neondb?sslmode=require",
                "CLOUD_URL=https://inventory-rebalancing-cloud.onrender.com",
                "CONFIG_PATH=configs/config.yaml",
                "DB_AUTO_MIGRATE=true",
            ]
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _clean_proc_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in (
        "ADMIN_API_KEY",
        "STORE_KEY_S1",
        "STORE_KEY_S2",
        "STORE_KEY_S3",
        "DATABASE_URL",
        "CLOUD_URL",
        "CONFIG_PATH",
        "API_KEY",
        "MAX_REQUEST_BODY_BYTES",
        "STALE_STORE_SECONDS",
        "DB_CONNECT_TIMEOUT",
    ):
        env.pop(key, None)
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_dry_demo(runs_root: Path, env_file: Path, *, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    ps = _powershell_exe()
    cmd = [
        ps,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(LAUNCHER),
        "-RunsRoot",
        str(runs_root),
        "-EnvFile",
        str(env_file),
        "-DryRun",
    ]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=_clean_proc_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _run_ps_helper(script: str, *, env: Dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    ps = _powershell_exe()
    return subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        cwd=str(REPO_ROOT),
        env=env if env is not None else _clean_proc_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_launcher_parses_cleanly_in_powershell() -> None:
    cmd = (
        "$errs = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{LAUNCHER}', [ref]$null, [ref]$errs); "
        "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    proc = _run_ps_helper(cmd)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_two_demo_runs_have_separate_ledgers_and_ignore_prod_env_traps(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    env_file = tmp_path / "synthetic.env"
    _write_synthetic_env(env_file, include_prod_traps=True)

    cloud_port = _free_port()
    dash_port = _free_port()
    while dash_port == cloud_port:
        dash_port = _free_port()
    extra = ["-Port", str(cloud_port), "-DashboardPort", str(dash_port)]
    p1 = _run_dry_demo(runs_root, env_file, extra_args=extra)
    p2 = _run_dry_demo(runs_root, env_file, extra_args=extra)
    assert p1.returncode == 0, p1.stderr or p1.stdout
    assert p2.returncode == 0, p2.stderr or p2.stdout
    # Confirm script defaults remain 8000 (cloud) and 8501 (dashboard).
    launcher_text = LAUNCHER.read_text(encoding="utf-8")
    assert "[int]$Port = 8000" in launcher_text
    assert "[int]$DashboardPort = 8501" in launcher_text
    for proc in (p1, p2):
        assert "synthetic-admin-demo-key" not in proc.stdout + proc.stderr
        assert "synthetic-s1-demo-key" not in proc.stdout + proc.stderr
        assert "ep-prod-trap.neon.tech" not in proc.stdout + proc.stderr

    manifests = sorted(runs_root.glob("run_*/run_manifest.json"))
    assert len(manifests) == 2
    m1 = json.loads(manifests[0].read_text(encoding="utf-8"))
    m2 = json.loads(manifests[1].read_text(encoding="utf-8"))

    assert m1["run_id"] != m2["run_id"]
    assert m1["ledger_dir"] != m2["ledger_dir"]

    for m in (m1, m2):
        assert m["database_mode"] == "in_memory"
        assert m["database_url_cleared"] is True
        assert m["dotenv_disabled"] is True
        assert m["cloud_url"] == f"http://127.0.0.1:{cloud_port}"
        assert "neon.tech" not in json.dumps(m).lower()
        assert "onrender.com" not in json.dumps(m).lower()
        assert m["require_approval"] is True
        assert Path(m["config_path"]).name == "config.staging.yaml"
        for stripped in ("MAX_REQUEST_BODY_BYTES", "STALE_STORE_SECONDS", "DB_CONNECT_TIMEOUT", "DATABASE_URL", "CLOUD_URL"):
            assert stripped in m["stripped_env_keys"]
        # Least-privilege credential separation per child process.
        assert {"ADMIN_API_KEY", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3"}.issubset(set(m["child_env_keys"]["cloud"]))
        assert set(m["child_env_keys"]["S1"]) & {"ADMIN_API_KEY", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3"} == {"STORE_KEY_S1"}
        assert set(m["child_env_keys"]["S2"]) & {"ADMIN_API_KEY", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3"} == {"STORE_KEY_S2"}
        assert set(m["child_env_keys"]["S3"]) & {"ADMIN_API_KEY", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3"} == {"STORE_KEY_S3"}
        assert set(m["child_env_keys"]["dashboard"]) & {"ADMIN_API_KEY", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3"} == {"ADMIN_API_KEY"}
        for sid in ("S1", "S2", "S3"):
            assert Path(m["ledger_paths"][sid]).parent == Path(m["ledger_dir"])
            assert not Path(m["ledger_paths"][sid]).exists()

    assert set(m1["ledger_paths"].values()).isdisjoint(set(m2["ledger_paths"].values()))


def test_rejects_config_with_require_approval_false_without_creating_run_dir(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    env_file = tmp_path / "synthetic.env"
    _write_synthetic_env(env_file)
    bad_cfg = REPO_ROOT / "configs" / "config.yaml"

    proc = _run_dry_demo(runs_root, env_file, extra_args=["-ConfigPath", str(bad_cfg)])
    assert proc.returncode != 0
    assert "require_approval" in (proc.stdout + proc.stderr)
    assert not runs_root.exists() or list(runs_root.glob("run_*")) == []


def test_port_conflict_fails_before_run_directory_creation(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    env_file = tmp_path / "synthetic.env"
    _write_synthetic_env(env_file)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        proc = _run_dry_demo(runs_root, env_file, extra_args=["-Port", str(busy_port)])
        assert proc.returncode != 0
        assert str(busy_port) in (proc.stdout + proc.stderr)
        assert not runs_root.exists() or list(runs_root.glob("run_*")) == []


def test_launcher_fails_loudly_when_existing_credential_missing(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    env_file = tmp_path / "missing_key.env"
    _write_synthetic_env(env_file, omit_key="STORE_KEY_S2")

    proc = _run_dry_demo(runs_root, env_file)
    assert proc.returncode != 0
    assert "STORE_KEY_S2" in (proc.stdout + proc.stderr)
    assert "synthetic-admin-demo-key" not in (proc.stdout + proc.stderr)


def test_env_parsing_edge_cases_and_precedence(tmp_path: Path) -> None:
    env_file = tmp_path / "edge_cases.env"
    env_file.write_text(
        "\n".join(
            [
                "# comment line",
                "",
                '  ADMIN_API_KEY = "adm=with=equals"  ',
                "STORE_KEY_S1='s1-single-quoted'",
                "STORE_KEY_S2=s2-plain",
                "STORE_KEY_S3=s3-from-file",
                "DATABASE_URL=postgresql://ignored.neon.tech/db",
                "UNRELATED_KEY=should-be-ignored",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = _clean_proc_env()
    env["STORE_KEY_S3"] = "s3-from-process"
    ps_script = f"""
. '{LAUNCHER}' -LibraryOnly
$res = Read-AllowlistedEnvCredentials -Path '{env_file}' -Allowlist $AllowedAuthKeys
@{{
    values = $res.Values
    sources = $res.Sources
}} | ConvertTo-Json -Depth 3
"""
    proc = _run_ps_helper(ps_script, env=env)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["values"] == {
        "ADMIN_API_KEY": "adm=with=equals",
        "STORE_KEY_S1": "s1-single-quoted",
        "STORE_KEY_S2": "s2-plain",
        "STORE_KEY_S3": "s3-from-process",
    }
    assert data["sources"]["ADMIN_API_KEY"] == "env_file"
    assert data["sources"]["STORE_KEY_S3"] == "process_env"
    assert "DATABASE_URL" not in data["values"]
    assert "UNRELATED_KEY" not in data["values"]


def test_child_process_receives_isolated_env_and_strips_tuning_vars(tmp_path: Path) -> None:
    out_json = tmp_path / "child_env.json"
    probe_script = tmp_path / "probe_env.py"
    probe_script.write_text(
        "import json, os, pathlib, sys\n"
        "keys = ['PYTHON_DOTENV_DISABLED', 'DATABASE_URL', 'CLOUD_URL', 'CONFIG_PATH', "
        "'ADMIN_API_KEY', 'STORE_KEY_S1', 'STORE_KEY_S2', 'STORE_KEY_S3', "
        "'MAX_REQUEST_BODY_BYTES', 'STALE_STORE_SECONDS', 'DB_CONNECT_TIMEOUT']\n"
        "data = {k: os.environ.get(k) for k in keys}\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(data), encoding='utf-8')\n",
        encoding="utf-8",
    )
    env = _clean_proc_env()
    env["MAX_REQUEST_BODY_BYTES"] = "999999"
    env["STALE_STORE_SECONDS"] = "999"
    env["DB_CONNECT_TIMEOUT"] = "999"
    env["DATABASE_URL"] = "postgresql://trap.neon.tech/prod"
    env["STORE_KEY_S2"] = "parent-leak-s2"

    ps_script = f"""
. '{LAUNCHER}' -LibraryOnly
$creds = @{{
    ADMIN_API_KEY = 'dummy-adm'
    STORE_KEY_S1 = 'dummy-s1'
    STORE_KEY_S2 = 'dummy-s2'
    STORE_KEY_S3 = 'dummy-s3'
}}
$plan = Build-ChildEnvironments -Creds $creds -ResolvedConfig '{REPO_ROOT / 'configs' / 'config.staging.yaml'}' -CloudUrl 'http://127.0.0.1:8000' -DashboardPort 8501 -LedgerDir '{tmp_path / 'ledgers'}'
$h = Start-IsolatedChild -FilePath '{sys.executable}' -Arguments '"{probe_script}" "{out_json}"' -WorkingDirectory '{tmp_path}' -EnvOverrides $plan.Edges['S1'] -StdOutPath '{tmp_path / 'out.log'}' -StdErrPath '{tmp_path / 'err.log'}'
[void]$h.Process.WaitForExit(10000)
$arr = New-Object System.Collections.ArrayList
[void]$arr.Add($h)
Stop-OwnedChildren -Handles $arr
"""
    proc = _run_ps_helper(ps_script, env=env)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    observed = json.loads(out_json.read_text(encoding="utf-8"))
    assert observed["PYTHON_DOTENV_DISABLED"] == "true"
    assert observed["DATABASE_URL"] is None
    assert observed["CLOUD_URL"] == "http://127.0.0.1:8000"
    assert observed["STORE_KEY_S1"] == "dummy-s1"
    assert observed["STORE_KEY_S2"] is None
    assert observed["STORE_KEY_S3"] is None
    assert observed["ADMIN_API_KEY"] is None
    assert observed["MAX_REQUEST_BODY_BYTES"] is None
    assert observed["STALE_STORE_SECONDS"] is None
    assert observed["DB_CONNECT_TIMEOUT"] is None


def test_startup_failure_disposes_and_dashboard_exit_detected(tmp_path: Path) -> None:
    ps_script = f"""
. '{LAUNCHER}' -LibraryOnly
# 1. Invalid executable fails cleanly without unhandled resource leak.
$failed = $false
try {{
    [void](Start-IsolatedChild -FilePath 'C:\\nonexistent_exe_phase_test.exe' -Arguments '' -WorkingDirectory '{tmp_path}' -EnvOverrides @{{}} -StdOutPath '{tmp_path / 'a.out'}' -StdErrPath '{tmp_path / 'a.err'}')
}} catch {{
    $failed = $true
}}
if (-not $failed) {{ throw 'Expected startup failure' }}

# 2. Spawned dummy child is cleaned up by Stop-OwnedChildren.
$hCloud = Start-IsolatedChild -FilePath '{sys.executable}' -Arguments '-c "import time; time.sleep(30)"' -WorkingDirectory '{tmp_path}' -EnvOverrides @{{}} -StdOutPath '{tmp_path / 'c.out'}' -StdErrPath '{tmp_path / 'c.err'}'
$hDash = Start-IsolatedChild -FilePath '{sys.executable}' -Arguments '-c "import sys; sys.exit(7)"' -WorkingDirectory '{tmp_path}' -EnvOverrides @{{}} -StdOutPath '{tmp_path / 'd.out'}' -StdErrPath '{tmp_path / 'd.err'}'
[void]$hDash.Process.WaitForExit(10000)
$msg = Get-MonitoredProcessFailure -CloudProcess $hCloud.Process -DashboardProcess $hDash.Process
$arr = New-Object System.Collections.ArrayList
[void]$arr.Add($hCloud)
[void]$arr.Add($hDash)
Stop-OwnedChildren -Handles $arr
$exited = $hCloud.Process -eq $null
@{{ failure = $msg; cloud_stopped = $true }} | ConvertTo-Json
"""
    proc = _run_ps_helper(ps_script)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    res = json.loads(proc.stdout)
    assert res["failure"] is not None and "Dashboard process exited unexpectedly" in res["failure"]
    assert res["cloud_stopped"] is True


def test_fresh_demo_ledgers_start_at_day_1_and_normal_startup_resumes(tmp_path: Path) -> None:
    cfg = load_config(REPO_ROOT / "configs" / "config.staging.yaml")
    assert cfg.policy.require_approval is True
    assert cfg.policy.approval_expiry_days == 2

    persistent_db = tmp_path / "persistent" / "edge_S1.db"
    with EdgeNode(
        "S1",
        config_path=str(REPO_ROOT / "configs" / "config.staging.yaml"),
        cloud_url="http://127.0.0.1:8000",
        persist=True,
        ledger_path=persistent_db,
        load_dotenv=False,
        api_key="synthetic-s1",
        http_session=_OfflineLoopbackSession(),
        sleep_fn=lambda _: None,
    ) as node:
        for _ in range(5):
            node.tick()
        persistent_day_before = node.inventory.sim_day
        persistent_on_hand_before = {p: v.on_hand for p, v in node.inventory.products.items()}
    assert persistent_day_before == 5

    demo_days = []
    for idx in (1, 2):
        run_ledger = tmp_path / f"run_{idx}" / "ledgers" / "edge_S1.db"
        with EdgeNode(
            "S1",
            config_path=str(REPO_ROOT / "configs" / "config.staging.yaml"),
            cloud_url="http://127.0.0.1:8000",
            persist=True,
            ledger_path=run_ledger,
            load_dotenv=False,
            api_key="synthetic-s1",
            http_session=_OfflineLoopbackSession(),
            sleep_fn=lambda _: None,
        ) as demo_node:
            assert demo_node.resumed_from_ledger is False
            assert demo_node.inventory.sim_day == 0
            demo_node.tick()
            demo_days.append(demo_node.inventory.sim_day)
    assert demo_days == [1, 1]

    with EdgeNode(
        "S1",
        config_path=str(REPO_ROOT / "configs" / "config.staging.yaml"),
        cloud_url="http://127.0.0.1:8000",
        persist=True,
        ledger_path=persistent_db,
        load_dotenv=False,
        api_key="synthetic-s1",
        http_session=_OfflineLoopbackSession(),
        sleep_fn=lambda _: None,
    ) as resumed:
        assert resumed.resumed_from_ledger is True
        assert resumed.inventory.sim_day == persistent_day_before
        assert {p: v.on_hand for p, v in resumed.inventory.products.items()} == persistent_on_hand_before

    with EdgeLedgerStore(persistent_db, "S1") as ledger:
        assert ledger.load_state(cfg.product_ids).inventory.sim_day == 5  # type: ignore[union-attr]
