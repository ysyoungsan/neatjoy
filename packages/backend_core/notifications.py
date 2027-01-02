"""PostgreSQL wake-up signals for the Flask and Worker queue consumers."""

import logging
from threading import Event

import psycopg
from psycopg import sql
from sqlalchemy import Engine

from backend_core.config import MessagingConfig
from backend_core.database import CONNECT_TIMEOUT_SECONDS, Database


logger = logging.getLogger(__name__)
_STOP_CHECK_SECONDS = 0.5


class PostgresListener:
    """Run one dedicated connection per listener, outside the application pool."""

    def __init__(self, engine: Engine, config: MessagingConfig, *, channel: str):
        if channel not in (config.ready_channel, config.updated_channel):
            raise ValueError("Unknown PostgreSQL notification channel")

        url = engine.url
        if config.listen_database_url is not None:
            url = Database.parse_url(config.listen_database_url.get_secret_value())
        self._args, options = engine.dialect.create_connect_args(url)
        self._options = {**options, "autocommit": True, "connect_timeout": CONNECT_TIMEOUT_SECONDS}
        self._listen = sql.SQL("LISTEN {}").format(sql.Identifier(channel))
        self._reconnect_delay = config.reconnect_delay_seconds

    def run(self, *, wake: Event, stop: Event) -> None:
        """Set wake when the consumer should check its queue. The caller owns both events."""
        while not stop.is_set():
            try:
                with psycopg.connect(*self._args, **self._options) as connection:
                    connection.execute(self._listen)
                    # LISTEN is committed. Check for work saved before (re)connecting.
                    wake.set()
                    while not stop.is_set():
                        # The timeout checks for shutdown without issuing polling queries.
                        for _ in connection.notifies(timeout=_STOP_CHECK_SECONDS, stop_after=1):
                            wake.set()
            except (psycopg.Error, OSError) as error:
                if stop.is_set():
                    return
                logger.warning(
                    "PostgreSQL listener failed (%s). Retrying in %s seconds.",
                    type(error).__name__, self._reconnect_delay,
                )
                stop.wait(self._reconnect_delay)
