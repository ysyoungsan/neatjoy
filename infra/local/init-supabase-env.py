"""Generate local Supabase and application database credentials."""

import base64
import hmac
import json
import os
import secrets
import time
from pathlib import Path


class LocalSupabaseEnv:
    """Create local credentials or add missing application role passwords."""

    def __init__(self, env_path: Path):
        self._env_path = env_path
        self._jwt_secret = secrets.token_hex(32)
        self._issued_at = int(time.time())

    @staticmethod
    def _base64url(value: bytes) -> bytes:
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    def _role_token(self, role: str) -> str:
        header = self._base64url(b'{"alg":"HS256","typ":"JWT"}')
        claims = {
            "iss": "supabase",
            "role": role,
            "iat": self._issued_at,
            "exp": self._issued_at + 10 * 365 * 24 * 60 * 60,
        }
        body = self._base64url(json.dumps(claims, separators=(",", ":")).encode())
        message = b".".join((header, body))
        signature = self._base64url(hmac.digest(self._jwt_secret.encode(), message, "sha256"))
        return b".".join((message, signature)).decode()

    def write(self) -> None:
        database_roles = {
            "LOCAL_SUPABASE_APP_PASSWORD": secrets.token_hex(24),
            "LOCAL_SUPABASE_MIGRATOR_PASSWORD": secrets.token_hex(24),
        }
        values = {
            "LOCAL_SUPABASE_DB_PASSWORD": secrets.token_hex(24),
            "LOCAL_SUPABASE_JWT_SECRET": self._jwt_secret,
            "LOCAL_SUPABASE_ANON_KEY": self._role_token("anon"),
            "LOCAL_SUPABASE_SERVICE_ROLE_KEY": self._role_token("service_role"),
            "LOCAL_SUPABASE_META_CRYPTO_KEY": secrets.token_hex(32),
            **database_roles,
        }

        try:
            file_descriptor = os.open(self._env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            with self._env_path.open("a+", encoding="utf-8") as env_file:
                env_file.seek(0)
                existing = env_file.read()
                names = {
                    line.partition("=")[0].strip().removeprefix("export ")
                    for line in existing.splitlines()
                }
                missing = "".join(
                    f"{name}={value}\n" for name, value in database_roles.items() if name not in names
                )
                if missing:
                    separator = "\n" if existing and not existing.endswith("\n") else ""
                    env_file.write(separator + missing)
            print("Updated infra/local/.env" if missing else "Keeping existing infra/local/.env")
            return

        with os.fdopen(file_descriptor, "w", encoding="utf-8") as env_file:
            env_file.writelines(f"{name}={value}\n" for name, value in values.items())
        print("Created infra/local/.env")


if __name__ == "__main__":
    LocalSupabaseEnv(Path(__file__).with_name(".env")).write()
