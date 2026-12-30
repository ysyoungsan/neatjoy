"""Generate local Supabase and application database credentials."""

import base64
import hmac
import json
import os
import secrets
import time
from pathlib import Path


class LocalSupabaseEnv:
    """Initialise local Compose settings without rotating existing credentials."""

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

        template = Path(__file__).with_name(".env.example").read_text(encoding="utf-8")
        descriptor = os.open(self._env_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "r+", encoding="utf-8") as env_file:
            existing = env_file.read()
            content = existing or template
            settings = {}
            for line in content.splitlines():
                key, separator, value = line.partition("=")
                if separator:
                    settings[key.strip().removeprefix("export ")] = value.strip()

            # Generate the JWT secret and its signed keys together on first setup.
            generated = database_roles if any(settings.get(key) for key in values) else values
            missing = {key: value for key, value in generated.items() if not settings.get(key)}
            if not missing:
                print("Keeping existing infra/local/.env")
                return

            lines = content.splitlines()
            for index, line in enumerate(lines):
                key = line.partition("=")[0].strip().removeprefix("export ")
                if key in missing:
                    lines[index] = f"{key}={missing.pop(key)}"
            lines.extend(f"{key}={value}" for key, value in missing.items())
            env_file.seek(0)
            env_file.write("\n".join(lines) + "\n")
            env_file.truncate()
        print("Updated infra/local/.env" if existing else "Created infra/local/.env")


if __name__ == "__main__":
    LocalSupabaseEnv(Path(__file__).with_name(".env")).write()
