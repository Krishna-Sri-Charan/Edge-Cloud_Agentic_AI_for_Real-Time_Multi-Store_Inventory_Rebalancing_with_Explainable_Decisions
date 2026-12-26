"""Alembic migration environment for cloud_service.db."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import inspect, text

from cloud_service.db import create_db_engine, metadata, normalize_database_url
from common.config import database_url

ALEMBIC_VERSION_NUM_LENGTH = 64


def _ensure_alembic_version_width(
    connection, min_length: int = ALEMBIC_VERSION_NUM_LENGTH
) -> None:
    """Ensure PostgreSQL alembic_version.version_num fits revision IDs longer than 32 chars."""
    if connection.dialect.name != "postgresql":
        return
    target_length = int(min_length)
    if target_length <= 0:
        raise ValueError("min_length must be positive")
    insp = inspect(connection)
    if not insp.has_table("alembic_version"):
        connection.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS alembic_version ("
                f"version_num VARCHAR({target_length}) NOT NULL, "
                f"CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)"
                f")"
            )
        )
        return
    cols = {c["name"]: c for c in insp.get_columns("alembic_version")}
    version_col = cols.get("version_num")
    current_length = getattr(version_col.get("type"), "length", None) if version_col else None
    if current_length is not None and int(current_length) < target_length:
        connection.execute(
            text(
                f"ALTER TABLE alembic_version "
                f"ALTER COLUMN version_num TYPE VARCHAR({target_length})"
            )
        )

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = metadata


def _resolve_url() -> str:
    attr_url = config.attributes.get("database_url")
    if attr_url:
        return normalize_database_url(str(attr_url))

    ini_url = (config.get_main_option("sqlalchemy.url") or "").strip()
    if ini_url:
        return normalize_database_url(ini_url)

    env_url = database_url()
    if env_url:
        return normalize_database_url(env_url)

    raise RuntimeError(
        "DATABASE_URL is not configured. Set DATABASE_URL or pass sqlalchemy.url to Alembic."
    )


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = _resolve_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = config.attributes.get("connection")
    if connectable is not None:
        context.configure(
            connection=connectable,
            target_metadata=target_metadata,
            render_as_batch=connectable.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            _ensure_alembic_version_width(connectable)
            context.run_migrations()
        return

    url = _resolve_url()
    engine = create_db_engine(url)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=connection.dialect.name == "sqlite",
            )
            with context.begin_transaction():
                _ensure_alembic_version_width(connection)
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
