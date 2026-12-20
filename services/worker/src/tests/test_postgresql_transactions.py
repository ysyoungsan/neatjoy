import pytest
from sqlalchemy import text


def test_transaction_rollback(db_session):

    with db_session.begin():
        db_session.execute(
            text("""
                CREATE TEMP TABLE transaction_test (
                    id INTEGER PRIMARY KEY
                ) ON COMMIT DROP
            """)
        )

        db_session.execute(
            text("""
                INSERT INTO transaction_test VALUES (1)
            """)
        )

    # Simulate a transaction failure.
    with pytest.raises(RuntimeError, match="Simulated failure"):

        with db_session.begin():
            db_session.execute(
                text("""
                    INSERT INTO transaction_test VALUES (2)
                """)
            )

            raise RuntimeError("Simulated failure")

    # Only the first record should remain.
    with db_session.begin():
        records = db_session.execute(
            text("SELECT id FROM transaction_test ORDER BY id")
        ).scalars().all()

        assert records == [1]