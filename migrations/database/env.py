import os
import sys
from collections.abc import Mapping
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from alembic.util import CommandError
from sqlalchemy import engine_from_config, pool

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "packages"))

from backend_core.db.models import Base

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise CommandError("Set DATABASE_URL before running NeatJoy migrations.")
    return url


def run_migrations_offline() -> None:
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = get_url()
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = url

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        default_schema = connection.dialect.default_schema_name
        # Alembic uses None for the connection's default schema in name filters.
        owned_tables = {
            (None if table.schema == default_schema else table.schema, table.name)
            for table in target_metadata.tables.values()
        }
        owned_schemas = {schema for schema, _ in owned_tables}

        def include_name(
            name: str | None, type_: str, parent_names: Mapping[str, object]
        ) -> bool:
            if type_ == "schema":
                return name in owned_schemas
            if type_ == "table":
                return (parent_names["schema_name"], name) in owned_tables
            return True

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            include_schemas=True,
            include_name=include_name,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
