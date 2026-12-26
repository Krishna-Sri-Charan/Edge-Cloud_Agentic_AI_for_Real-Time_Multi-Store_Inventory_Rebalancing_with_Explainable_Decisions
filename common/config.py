"""
Configuration loading.

Everything in this project is driven by ONE yaml file (configs/config.yaml).
This module turns that file into typed Python objects so the rest of the code
never has to do dictionary look-ups like cfg["policy"]["min_days_of_cover"].

Beginner note
-------------
`@dataclass` gives you a small class with automatic __init__ / __repr__.
We use it here as a "typed dictionary": it documents exactly which settings
exist, and your editor can autocomplete them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import yaml

# Repository root = the folder that contains configs/, edge_service/, ...
ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "configs" / "config.yaml"
DATA_DIR = ROOT_DIR / "data"
ARTIFACT_DIR = ROOT_DIR / "ml_models" / "artifacts"
REPORT_DIR = ROOT_DIR / "reports"


# --------------------------------------------------------------------------- #
# Small typed sections
# --------------------------------------------------------------------------- #
@dataclass
class StoreConfig:
    id: str
    name: str
    demand_factor: float
    initial_cover_days: float


@dataclass
class ProductConfig:
    id: str
    name: str
    category: str
    base_demand: float
    unit_cost: float


@dataclass
class DemandEvent:
    """A scripted demand shock used to create a visible shortage in the demo."""
    name: str
    store_id: str
    product_ids: List[str]
    start_day: int
    end_day: int
    multiplier: float


@dataclass
class DemandConfig:
    weekly_pattern: List[float]
    trend_per_day: float
    noise_cv: float
    spike_probability: float
    spike_multiplier_min: float
    spike_multiplier_max: float


@dataclass
class SimulationConfig:
    seed: int
    start_date: date
    history_days: int
    horizon_days: int
    demand: DemandConfig
    events: List[DemandEvent] = field(default_factory=list)


@dataclass
class ForecastingConfig:
    decensor_enabled: bool = True
    decensor_uplift: float = 1.15
    decensor_window: int = 28


@dataclass
class PolicyConfig:
    forecast_horizon_days: int
    min_days_of_cover: float
    target_days_of_cover: float
    excess_days_of_cover: float
    donor_keep_days_of_cover: float
    service_level_z: float
    min_transfer_qty: int
    max_transfer_qty: int
    transfer_lead_time_days: int
    require_approval: bool = False
    approval_expiry_days: int = 2

    def __post_init__(self) -> None:
        if self.approval_expiry_days < 0:
            raise ValueError(
                f"policy.approval_expiry_days must be >= 0, got {self.approval_expiry_days}"
            )


@dataclass
class CostConfig:
    holding_cost_per_unit_per_day: float
    stockout_penalty_per_unit: float
    transfer_fixed_cost: float
    transfer_cost_per_unit: float


@dataclass
class SupplierConfig:
    enabled: bool
    review_period_days: int
    lead_time_days: int
    order_up_to_days: int


@dataclass
class EdgeConfig:
    tick_seconds: float
    days_per_tick: int
    recent_sales_window: int
    persist_ledger: bool = True
    ledger_dir: str = "data"
    sales_source: str = "simulated"
    replay_csv_path: str = ""
    request_timeout_seconds: float = 30.0
    http_max_retries: int = 3
    http_backoff_base_seconds: float = 0.5
    http_backoff_max_seconds: float = 8.0
    local_store_agent_enabled: bool = True


DEFAULT_DEV_CORS_ORIGINS: List[str] = ["http://localhost:8501", "http://127.0.0.1:8501"]
DEFAULT_MAX_REQUEST_BODY_BYTES = 1_048_576
VALID_ENVIRONMENTS = {"development", "production"}


@dataclass
class CloudConfig:
    host: str
    port: int
    base_url: str
    coordinate_on_every_update: bool
    max_sim_day: int = 3650
    auto_migrate: bool = False
    db_connect_timeout_seconds: int = 10
    max_request_body_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES
    stale_store_seconds: int = 60
    log_level: str = "INFO"


# --------------------------------------------------------------------------- #
# Top level config object
# --------------------------------------------------------------------------- #
@dataclass
class AppConfig:
    meta: Dict[str, Any]
    simulation: SimulationConfig
    stores: List[StoreConfig]
    products: List[ProductConfig]
    policy: PolicyConfig
    forecasting: ForecastingConfig
    costs: CostConfig
    supplier: SupplierConfig
    edge: EdgeConfig
    cloud: CloudConfig
    dashboard: Dict[str, Any]

    # -- convenience look-ups -------------------------------------------------
    @property
    def store_ids(self) -> List[str]:
        return [s.id for s in self.stores]

    @property
    def product_ids(self) -> List[str]:
        return [p.id for p in self.products]

    def store(self, store_id: str) -> StoreConfig:
        for s in self.stores:
            if s.id == store_id:
                return s
        raise KeyError(f"Unknown store_id '{store_id}'. Known: {self.store_ids}")

    def product(self, product_id: str) -> ProductConfig:
        for p in self.products:
            if p.id == product_id:
                return p
        raise KeyError(f"Unknown product_id '{product_id}'. Known: {self.product_ids}")

    @property
    def history_end_date(self) -> date:
        """Last date covered by the generated history file."""
        from datetime import timedelta
        return self.simulation.start_date + timedelta(days=self.simulation.history_days - 1)


def _as_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def load_config(path: Optional[str | Path] = None) -> AppConfig:
    """Read the YAML config file and return a typed AppConfig."""
    if path is None:
        path = os.getenv("CONFIG_PATH", str(DEFAULT_CONFIG_PATH))
    path = Path(path)
    if not path.is_absolute():
        path = ROOT_DIR / path
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)

    sim_raw = raw["simulation"]
    simulation = SimulationConfig(
        seed=int(sim_raw["seed"]),
        start_date=_as_date(sim_raw["start_date"]),
        history_days=int(sim_raw["history_days"]),
        horizon_days=int(sim_raw["horizon_days"]),
        demand=DemandConfig(**sim_raw["demand"]),
        events=[DemandEvent(**e) for e in sim_raw.get("events", [])],
    )

    return AppConfig(
        meta=raw.get("meta", {}),
        simulation=simulation,
        stores=[StoreConfig(**s) for s in raw["stores"]],
        products=[ProductConfig(**p) for p in raw["products"]],
        policy=PolicyConfig(**raw["policy"]),
        forecasting=ForecastingConfig(**raw.get("forecasting", {})),
        costs=CostConfig(**raw["costs"]),
        supplier=SupplierConfig(**raw["supplier"]),
        edge=EdgeConfig(**raw["edge"]),
        cloud=CloudConfig(**raw["cloud"]),
        dashboard=raw.get("dashboard", {"refresh_seconds": 5}),
    )


def load_dotenv_if_present() -> None:
    """Load key=value pairs from a .env file into os.environ (optional dependency)."""
    env_path = ROOT_DIR / ".env"
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv  # type: ignore
        load_dotenv(env_path)
    except ImportError:  # tiny fallback so python-dotenv stays optional
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def cloud_base_url(cfg: AppConfig, *, load_dotenv: bool = False) -> str:
    """CLOUD_URL from the environment wins over the value in the YAML file.

    Does not load ``.env`` unless ``load_dotenv=True`` is explicitly requested.
    """
    if load_dotenv:
        load_dotenv_if_present()
    return os.getenv("CLOUD_URL", cfg.cloud.base_url).rstrip("/")


def api_key() -> str:
    """Deprecated legacy shared API key (no longer used for authorization)."""
    load_dotenv_if_present()
    return os.getenv("API_KEY", "").strip()


def environment(*, load_dotenv: bool = True) -> str:
    """Return normalized deployment environment ('development' or 'production')."""
    if load_dotenv:
        load_dotenv_if_present()
    raw = os.getenv("ENVIRONMENT", "").strip().lower()
    if not raw:
        return "development"
    if raw not in VALID_ENVIRONMENTS:
        raise ValueError(
            f"Invalid ENVIRONMENT={raw!r}. Expected one of {sorted(VALID_ENVIRONMENTS)}"
        )
    return raw


def store_api_keys() -> Dict[str, str]:
    """Map store_id -> secret from non-empty STORE_KEY_<id> environment variables."""
    load_dotenv_if_present()
    prefix = "STORE_KEY_"
    keys: Dict[str, str] = {}
    for name, value in os.environ.items():
        if not name.startswith(prefix):
            continue
        store_id = name[len(prefix):]
        secret = value.strip()
        if store_id and secret:
            keys[store_id] = secret
    return keys


def store_api_key(store_id: str, *, load_dotenv: bool = False) -> str:
    """Return the configured per-store secret for store_id, or empty string.

    Does not load ``.env`` unless ``load_dotenv=True`` is explicitly requested.
    """
    if load_dotenv:
        load_dotenv_if_present()
    return os.getenv(f"STORE_KEY_{store_id}", "").strip()


def admin_api_key() -> str:
    """Return the configured administrator secret (ADMIN_API_KEY), or empty string."""
    load_dotenv_if_present()
    return os.getenv("ADMIN_API_KEY", "").strip()


def _validate_cors_origin(origin: str) -> str:
    cleaned = origin.strip().rstrip("/")
    if not cleaned:
        raise ValueError("CORS_ORIGINS contains an empty entry")
    if "*" in cleaned:
        raise ValueError("CORS_ORIGINS must not contain wildcard '*'")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Invalid CORS origin entry: {cleaned!r}")
    return cleaned


def cors_allowed_origins(env: Optional[str] = None) -> List[str]:
    """Return validated CORS origin allowlist from CORS_ORIGINS."""
    load_dotenv_if_present()
    resolved_env = env if env is not None else environment()
    raw = os.getenv("CORS_ORIGINS", "")
    if not raw.strip():
        if resolved_env == "production":
            return []
        return list(DEFAULT_DEV_CORS_ORIGINS)
    origins = [_validate_cors_origin(part) for part in raw.split(",") if part.strip()]
    if not origins:
        raise ValueError("CORS_ORIGINS must specify at least one valid origin or be empty")
    return origins


def max_request_body_bytes(default: int = DEFAULT_MAX_REQUEST_BODY_BYTES) -> int:
    """Return configured maximum HTTP request body size in bytes."""
    load_dotenv_if_present()
    raw = os.getenv("MAX_REQUEST_BODY_BYTES", "").strip()
    if not raw:
        if default <= 0:
            raise ValueError(f"MAX_REQUEST_BODY_BYTES must be > 0, got {default}")
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"MAX_REQUEST_BODY_BYTES must be > 0, got {value}")
    return value


def database_url() -> str:
    """Return configured DATABASE_URL, or empty string for in-memory state."""
    load_dotenv_if_present()
    return os.getenv("DATABASE_URL", "").strip()


def db_auto_migrate(default: bool = False) -> bool:
    """Whether to run Alembic migrations automatically during cloud startup."""
    load_dotenv_if_present()
    raw = os.getenv("DB_AUTO_MIGRATE", "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def db_connect_timeout(default: int = 10) -> int:
    """PostgreSQL connect timeout in seconds (falls back to default if unset)."""
    load_dotenv_if_present()
    raw = os.getenv("DB_CONNECT_TIMEOUT", "").strip()
    if not raw:
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"DB_CONNECT_TIMEOUT must be > 0, got {value}")
    return value


def edge_persist_ledger(default: bool = True, *, load_dotenv: bool = False) -> bool:
    """Whether the edge node persists its inventory ledger to local SQLite."""
    if load_dotenv:
        load_dotenv_if_present()
    raw = os.getenv("EDGE_PERSIST_LEDGER", "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(
        f"Invalid EDGE_PERSIST_LEDGER={raw!r}. Expected a boolean (true/false/1/0)."
    )


def edge_ledger_dir(default: str = "data", *, load_dotenv: bool = False) -> Path:
    """Resolve the directory used for per-store edge SQLite ledger files."""
    if load_dotenv:
        load_dotenv_if_present()
    raw = os.getenv("EDGE_LEDGER_DIR", "").strip() or default
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


def stale_store_seconds(default: int = 60) -> int:
    """Seconds without a heartbeat before a reporting store is flagged STALE."""
    load_dotenv_if_present()
    raw = os.getenv("STALE_STORE_SECONDS", "").strip()
    if not raw:
        if default <= 0:
            raise ValueError(f"stale_store_seconds must be > 0, got {default}")
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"STALE_STORE_SECONDS must be > 0, got {value}")
    return value


def log_level(default: str = "INFO", *, load_dotenv: bool = True) -> str:
    """Return configured log level name from LOG_LEVEL env var or config default."""
    if load_dotenv:
        load_dotenv_if_present()
    valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    raw = os.getenv("LOG_LEVEL", "").strip().upper()
    candidate = raw or default.strip().upper()
    if candidate not in valid:
        raise ValueError(f"Invalid LOG_LEVEL={candidate!r}. Expected one of {sorted(valid)}")
    return candidate


def log_format(env: Optional[str] = None, *, load_dotenv: bool = True) -> str:
    """Return ``json`` or ``text`` from LOG_FORMAT env var (JSON default in production)."""
    if load_dotenv:
        load_dotenv_if_present()
    raw = os.getenv("LOG_FORMAT", "").strip().lower()
    if not raw:
        resolved_env = env if env is not None else environment(load_dotenv=load_dotenv)
        return "json" if resolved_env == "production" else "text"
    if raw not in {"json", "text"}:
        raise ValueError(f"Invalid LOG_FORMAT={raw!r}. Expected 'json' or 'text'")
    return raw
