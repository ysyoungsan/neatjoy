from sqlalchemy import inspect, text


def test_postgresql_connection(postgres_engine):
    with postgres_engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        assert connection.scalar(text("SELECT current_database()")) == "postgres"
        tables = inspect(connection).get_table_names(schema="neatjoy")
        required_tables = {
            "business_owners",
            "tickets",
            "states",
            "workflows",
            "jobs",
            "job_attempts",
            "step_runs",
            "job_outputs",
        }
        assert required_tables.issubset(tables)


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
                    ) AS can_insert,
                    has_table_privilege(current_user, 'neatjoy.states', 'SELECT') AS read_state,
                    has_table_privilege(current_user, 'neatjoy.states', 'INSERT') AS append_state,
                    has_table_privilege(current_user, 'neatjoy.states', 'UPDATE, DELETE, TRUNCATE')
                        AS change_history,
                    has_table_privilege(current_user, 'neatjoy.business_owners', 'SELECT') AS read_owners,
                    has_table_privilege(current_user, 'neatjoy.business_owners', 'INSERT, UPDATE, DELETE, TRUNCATE')
                        AS change_owners
            """)
        ).mappings().one()

        assert result["current_user"] == result["session_user"] == "neatjoy_app"
        assert result["schema_usage"] and result["can_select"] and result["can_insert"]
        assert result["read_state"] and result["append_state"]
        assert not result["change_history"]
        assert result["read_owners"] and not result["change_owners"]
