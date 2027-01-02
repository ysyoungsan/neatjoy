"""Provision NeatJoy's private PGMQ queues as the extension owner."""

import argparse
import os
import sys

from psycopg import sql
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from backend_core.config import MessagingConfig
from backend_core.database import Database


class PgmqSetup:
    def __init__(self, config: MessagingConfig):
        self.queues = (config.execution_queue, config.events_queue)

    def run(self, engine: Engine) -> None:
        with engine.begin() as connection:
            # Serialise setup runs, including the first extension installation.
            connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('neatjoy-setup-pgmq', 0))"))
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS pgmq"))
            connection.execute(text("GRANT USAGE ON SCHEMA pgmq TO neatjoy_app"))
            for name in self.queues:
                self._ensure_queue(connection, name)
                self._grant_access(connection, name)

    @staticmethod
    def _ensure_queue(connection: Connection, name: str) -> None:
        # Never adopt unrelated tables or replace an existing queue and its messages.
        existing = connection.execute(text("""
            SELECT (SELECT NOT is_unlogged AND NOT is_partitioned
                    FROM pgmq.meta WHERE queue_name = :name) AS durable,
                   count(*) AS table_count,
                   bool_and(relkind = 'r' AND relpersistence = 'p') AS logged
            FROM pg_catalog.pg_class
            WHERE relnamespace = 'pgmq'::regnamespace AND relname IN (:queue, :archive)
        """), {"name": name, "queue": f"q_{name}", "archive": f"a_{name}"}).one()
        if existing.durable is None and existing.table_count == 0:
            connection.execute(text("SELECT pgmq.create(:name)"), {"name": name})
        elif not existing.durable or existing.table_count != 2 or not existing.logged:
            raise ValueError(f"Expected a durable, non-partitioned PGMQ queue and archive for {name}")

    @staticmethod
    def _grant_access(connection: Connection, name: str) -> None:
        # Reading updates visibility and the read count. Archiving returns only the ID.
        grants = sql.SQL("""
            REVOKE ALL ON {queue}, {archive}
                FROM PUBLIC, anon, authenticated, service_role, neatjoy_migrator, neatjoy_app;
            GRANT SELECT, DELETE, INSERT (vt, message, headers), UPDATE (vt, read_ct)
                ON {queue} TO neatjoy_app;
            GRANT INSERT (msg_id, read_ct, enqueued_at, vt, message, headers), SELECT (msg_id)
                ON {archive} TO neatjoy_app;
        """).format(
            queue=sql.Identifier("pgmq", f"q_{name}"),
            archive=sql.Identifier("pgmq", f"a_{name}"),
        )
        connection.exec_driver_sql(grants.as_string())

    @classmethod
    def main(cls) -> int:
        argparse.ArgumentParser(description=__doc__).parse_args()
        try:
            setup = cls(MessagingConfig.from_env())
            engine = Database.create_engine(os.getenv("DATABASE_URL", ""))
            try:
                setup.run(engine)
            finally:
                engine.dispose()
        except ValueError as error:
            print(f"Invalid PGMQ setup. {error}", file=sys.stderr)
            return 1
        except SQLAlchemyError:
            print("PGMQ setup failed. Check DATABASE_URL, extension availability and owner permissions.",
                  file=sys.stderr)
            return 1
        print(f"PGMQ queues ready: {', '.join(setup.queues)}")
        return 0


if __name__ == "__main__":
    raise SystemExit(PgmqSetup.main())
