"""
Structured, credential-safe logging configuration (Phase 10 / Q10).

Uses Python's standard library only (zero new dependencies) and supports:
- Single-line JSON logs (default in ``ENVIRONMENT=production`` or ``LOG_FORMAT=json``)
- Readable console text logs (default in development or ``LOG_FORMAT=text``)
- Request correlation via ``contextvars`` (``X-Request-ID`` header)
- Automatic secret redaction for API keys, URL passwords, and ``DATABASE_URL`` values
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, TextIO

REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^:@/\s]+):([^@/\s]+)@")
_API_KEY_KV_RE = re.compile(r"(?i)\b(x-api-key|api[_-]?key|authorization)(\s*[:=]\s*)([^\s,;'\"]+)")
_VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_HANDLER_MARKER = "_inventory_rebalancing_handler"

_request_id_var: ContextVar[str] = ContextVar("inventory_request_id", default="")


def get_request_id() -> str:
    """Return the active request correlation ID, or empty string outside a request."""
    return _request_id_var.get()


def set_request_id(request_id: str) -> Token[str]:
    """Bind a request correlation ID to the current execution context."""
    return _request_id_var.set(request_id)


def reset_request_id(token: Token[str]) -> None:
    """Restore the previous request correlation ID."""
    _request_id_var.reset(token)


def normalize_request_id(raw: Optional[str]) -> str:
    """Accept a safe incoming X-Request-ID or generate a fresh UUID hex token."""
    cleaned = (raw or "").strip()
    if _SAFE_REQUEST_ID_RE.fullmatch(cleaned):
        return cleaned
    return uuid.uuid4().hex


def _env_secrets() -> List[str]:
    secrets: List[str] = []
    for name, value in os.environ.items():
        if name in {"ADMIN_API_KEY", "API_KEY", "DATABASE_URL"} or name.startswith("STORE_KEY_"):
            token = value.strip()
            if len(token) >= 4:
                secrets.append(token)
    return secrets


def redact_sensitive_text(text: str, extra_secrets: Optional[Sequence[str]] = None) -> str:
    """Redact API keys, URL passwords, and configured secret env values from text."""
    cleaned = str(text)
    if not cleaned:
        return cleaned
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1***:***@", cleaned)
    cleaned = _API_KEY_KV_RE.sub(r"\1\2***", cleaned)

    candidates: Iterable[str] = list(_env_secrets()) + list(extra_secrets or ())
    # Longest first avoids partial replacements leaving suffixes behind.
    for secret in sorted({s for s in candidates if s}, key=len, reverse=True):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def _redact_value(value: Any, extra_secrets: Optional[Sequence[str]] = None) -> Any:
    if isinstance(value, str):
        return redact_sensitive_text(value, extra_secrets)
    if isinstance(value, dict):
        return {str(k): _redact_value(v, extra_secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(v, extra_secrets) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_sensitive_text(str(value), extra_secrets)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that strips secrets from messages, extra fields, and tracebacks."""

    def __init__(self, extra_secrets: Optional[Sequence[str]] = None) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in (extra_secrets or ()) if s)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_sensitive_text(rendered, self._extra_secrets)
        record.args = ()

        req_id = getattr(record, "request_id", None) or get_request_id()
        if req_id:
            record.request_id = redact_sensitive_text(str(req_id), self._extra_secrets)

        if isinstance(record.exc_text, str) and record.exc_text:
            record.exc_text = redact_sensitive_text(record.exc_text, self._extra_secrets)

        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            record.fields = _redact_value(fields, self._extra_secrets)
        return True


class JsonLogFormatter(logging.Formatter):
    """Single-line JSON formatter suitable for Render, Docker, and log aggregators."""

    def __init__(self, service_name: Optional[str] = None) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_text(record.getMessage()),
        }
        if self.service_name:
            payload["service"] = self.service_name
        req_id = getattr(record, "request_id", None) or get_request_id()
        if req_id:
            payload["request_id"] = redact_sensitive_text(str(req_id))
        event = getattr(record, "event", None)
        if event:
            payload["event"] = str(event)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict) and fields:
            payload["fields"] = _redact_value(fields)
        if record.exc_info:
            payload["exception"] = redact_sensitive_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextLogFormatter(logging.Formatter):
    """Readable single-line console formatter for local development."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        req_id = getattr(record, "request_id", None) or get_request_id()
        req_part = f" [req={redact_sensitive_text(str(req_id))}]" if req_id else ""
        msg = redact_sensitive_text(record.getMessage())
        line = f"{ts} {record.levelname:<7} {record.name}{req_part} {msg}"
        if record.exc_info:
            line += "\n" + redact_sensitive_text(self.formatException(record.exc_info))
        return line


def resolve_log_level(raw_level: Optional[str] = None, default: str = "INFO") -> str:
    """Resolve and validate a standard Python logging level name (raises on invalid explicit value)."""
    if raw_level is not None:
        candidate = raw_level.strip().upper()
    else:
        candidate = os.getenv("LOG_LEVEL", "").strip().upper()
    if not candidate:
        candidate = default.strip().upper()
    if candidate not in _VALID_LEVELS:
        raise ValueError(f"Invalid LOG_LEVEL={candidate!r}. Expected one of {sorted(_VALID_LEVELS)}")
    return candidate


def resolve_log_format(raw_format: Optional[str] = None, env_name: Optional[str] = None) -> str:
    """Resolve ``json`` or ``text`` log format (JSON by default in production; raises on invalid)."""
    if raw_format is not None:
        candidate = raw_format.strip().lower()
    else:
        candidate = os.getenv("LOG_FORMAT", "").strip().lower()
    if candidate:
        if candidate not in {"json", "text"}:
            raise ValueError(f"Invalid LOG_FORMAT={candidate!r}. Expected 'json' or 'text'")
        return candidate
    resolved_env = (
        env_name if env_name is not None else os.getenv("ENVIRONMENT", "development")
    ).strip().lower()
    return "json" if resolved_env == "production" else "text"


def configure_logging(
    *,
    level: Optional[str] = None,
    log_format: Optional[str] = None,
    service_name: Optional[str] = None,
    stream: Optional[TextIO] = None,
    env_name: Optional[str] = None,
) -> logging.Logger:
    """
    Idempotently configure the root logger with structured formatting and redaction.

    Replaces any previously installed handler created by this function so
    repeated imports or test setup never duplicate log lines.
    """
    resolved_level = resolve_log_level(level)
    resolved_format = resolve_log_format(log_format, env_name=env_name)

    root = logging.getLogger()
    root.setLevel(getattr(logging, resolved_level))

    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARKER, False):
            root.removeHandler(existing)

    handler = logging.StreamHandler(stream or sys.stdout)
    setattr(handler, _HANDLER_MARKER, True)
    handler.setLevel(getattr(logging, resolved_level))
    handler.addFilter(SecretRedactionFilter())
    if resolved_format == "json":
        handler.setFormatter(JsonLogFormatter(service_name=service_name))
    else:
        handler.setFormatter(TextLogFormatter())
    root.addHandler(handler)
    return root
