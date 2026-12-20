import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text


PROJECT_ROOT = Path(__file__).resolve().parents[4]

load_dotenv(
    PROJECT_ROOT / "infra" / "local" / ".env"
)


def test_postgresql_connection():
    database_url = os.environ["LOCAL_SUPABASE_DB_PASSWORD"]

    engine = create_engine(database_url)

    try:
        with engine.connect() as connection:
            connection.execute(
                text("SET TRANSACTION READ ONLY")
            )

            assert connection.scalar(
                text("SELECT current_database()")
            ) == "postgres"

            tables = inspect(connection).get_table_names(
                schema="neatjoy"
            )

            required_tables = {
                "tickets",
                "states",
                "workflows",
                "jobs",
                "job_attempts",
                "step_runs",
                "job_outputs",
            }

            assert required_tables.issubset(tables)

    finally:
        engine.dispose()


def test_database_permissions(db_session):
    with db_session.begin():
        result = db_session.execute(
            text("""
                SELECT
                    current_user,
                    session_user,
                    has_schema_privilege(
                        current_user,
                        'neatjoy',
                        'USAGE'
                    ) AS schema_usage,
                    has_table_privilege(
                        current_user,
                        'neatjoy.workflows',
                        'SELECT'
                    ) AS can_select,
                    has_table_privilege(
                        current_user,
                        'neatjoy.workflows',
                        'INSERT'
                    ) AS can_insert
            """)
        ).mappings().one()

        print(dict(result))