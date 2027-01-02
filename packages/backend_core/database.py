"""Shared PostgreSQL connection setup for the API and Worker."""

from dataclasses import dataclass

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session


CONNECT_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class Database:
    """Share an Engine across operations and open a fresh Session for each."""

    engine: Engine

    @staticmethod
    def parse_url(url: str) -> URL:
        """Check a connection URL without opening a connection or logging credentials."""
        message = "Expected a PostgreSQL URL using the postgresql+psycopg dialect."
        try:
            database_url = make_url(url.strip())
        except (ArgumentError, ValueError):
            raise ArgumentError(message) from None
        if database_url.drivername != "postgresql+psycopg":
            raise ArgumentError(message)
        return database_url

    @staticmethod
    def create_engine(url: str) -> Engine:
        return create_engine(
            Database.parse_url(url),
            connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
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
