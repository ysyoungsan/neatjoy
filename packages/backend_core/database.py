"""Shared PostgreSQL connection setup for the API and Worker."""

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


def create_database_engine(url: str) -> Engine:
    message = "Set DATABASE_URL to a PostgreSQL URL using the postgresql+psycopg dialect."
    try:
        database_url = make_url(url.strip())
    except (ArgumentError, ValueError):
        raise ArgumentError(message) from None
    if database_url.drivername != "postgresql+psycopg":
        raise ArgumentError(message)

    return create_engine(
        database_url,
        connect_args={"connect_timeout": 5},
        hide_parameters=True,
        pool_pre_ping=True,
    )


def check_database(engine: Engine) -> None:
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1").scalar_one()
