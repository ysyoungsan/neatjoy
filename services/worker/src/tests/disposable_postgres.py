"""Start a private PostgreSQL cluster for tests that commit data."""
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import URL


DISPOSABLE_QUEUE_TESTS = [
    pytest.mark.skipif(os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL"),
    pytest.mark.usefixtures("require_pgmq"),
]


class DisposablePostgres:
    def __init__(self):
        self.image = os.getenv("NEATJOY_TEST_POSTGRES_IMAGE", "").strip()
        self.password = secrets.token_hex(24)

    @contextmanager
    def app_url(self):
        cluster = self._docker_cluster if self.image else self._native_cluster
        with cluster() as port:
            url = URL.create("postgresql+psycopg", host="127.0.0.1", port=port,
                             username="postgres", password=self.password, database="postgres")
            with self._connect(url) as admin:
                self._create_roles(admin)

            migrator = url.set(username="neatjoy_migrator")
            config = Path(__file__).resolve().parents[4] / "migrations/database/alembic.ini"
            subprocess.run(
                [sys.executable, "-m", "alembic", "-c", config, "upgrade", "head"],
                env={**os.environ, "DATABASE_URL": migrator.render_as_string(hide_password=False)},
                check=True,
            )
            yield url.set(username="neatjoy_app")

    @staticmethod
    def _connect(url):
        # Docker publishes the port before PostgreSQL is ready for connections.
        deadline = time.monotonic() + 30
        while True:
            try:
                return psycopg.connect(host=url.host, port=url.port, dbname=url.database,
                                       user=url.username, password=url.password, connect_timeout=2)
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)

    def _create_roles(self, admin):
        # Supabase provides these roles. Plain PostgreSQL needs them for Alembic.
        existing = {row[0] for row in admin.execute("SELECT rolname FROM pg_roles")}
        for role in {"anon", "authenticated", "service_role"} - existing:
            admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        for role in ("neatjoy_migrator", "neatjoy_app"):
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(self.password),
            ))
        admin.execute("GRANT CREATE ON DATABASE postgres TO neatjoy_migrator")
        admin.execute("GRANT CREATE ON SCHEMA public TO neatjoy_migrator")

    @contextmanager
    def _docker_cluster(self):
        if self.image.startswith("-"):
            raise ValueError("NEATJOY_TEST_POSTGRES_IMAGE must be a local image name")
        # Keep the Supabase startup scripts. They set extension ownership rules.
        container = subprocess.run(
            [
                "docker", "run", "--rm", "--detach", "--pull=never",
                "--publish", "127.0.0.1::5432",
                "--tmpfs", "/var/lib/postgresql/data",
                "--env", "POSTGRES_PASSWORD",
                "--env", "POSTGRES_HOST_AUTH_METHOD=scram-sha-256",
                self.image,
            ],
            env={**os.environ, "POSTGRES_PASSWORD": self.password},
            check=True, stdout=subprocess.PIPE, text=True,
        ).stdout.strip()
        try:
            address = subprocess.check_output(
                ["docker", "port", container, "5432/tcp"], text=True,
            ).strip()
            host, port = address.rsplit(":", 1)
            if host != "127.0.0.1":
                raise RuntimeError("Test PostgreSQL must only listen on loopback")
            yield int(port)
        finally:
            subprocess.run(["docker", "stop", "--timeout", "5", container], check=True)

    @contextmanager
    def _native_cluster(self):
        if not all(shutil.which(command) for command in ("initdb", "pg_ctl")):
            raise RuntimeError("Add PostgreSQL server tools to PATH or set NEATJOY_TEST_POSTGRES_IMAGE")
        with TemporaryDirectory(prefix="neatjoy-pg-") as directory:
            root = Path(directory)
            data = root / "data"
            password_file = root / "password"
            password_file.write_text(self.password + "\n", encoding="ascii")

            def pg(command, *args):
                subprocess.run([command, "-D", data, *args], check=True)

            pg("initdb", "-U", "postgres", "-E", "UTF8", "--locale=C",
               "--auth=scram-sha-256", "--pwfile", password_file, "--no-sync")
            password_file.unlink()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            pg("pg_ctl", "-w", "-l", root / "server.log", "-o", f"-h 127.0.0.1 -p {port}", "start")
            try:
                yield port
            finally:
                pg("pg_ctl", "-w", "-m", "fast", "stop")
