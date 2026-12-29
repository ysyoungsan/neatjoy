"""Shared PostgreSQL connection setup for the API and Worker."""

from dataclasses import dataclass

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class Database:
    """Share an Engine across operations and open a fresh Session for each."""

    engine: Engine

    @staticmethod
    def create_engine(url: str) -> Engine:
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

    def session(self) -> Session:
        return Session(self.engine)

    @staticmethod
    def set_transaction_timeout(session: Session, seconds: int) -> None:
        session.execute(
            text("SELECT set_config('lock_timeout', :timeout, true), "
                 "set_config('statement_timeout', :timeout, true)"),
            {"timeout": f"{seconds * 1000}ms"},
        )

    def check(self) -> None:
        with self.engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1").scalar_one()
