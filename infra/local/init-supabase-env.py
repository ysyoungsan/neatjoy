"""Generate local Supabase and application database credentials."""

import base64
import hmac
import json
import os
import secrets
import time
from pathlib import Path


def base64url(value: bytes) -> bytes:
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def role_token(role: str, secret: str, issued_at: int) -> str:
    header = base64url(b'{"alg":"HS256","typ":"JWT"}')
    claims = {
        "iss": "supabase",
        "role": role,
        "iat": issued_at,
        "exp": issued_at + 10 * 365 * 24 * 60 * 60,
    }
    body = base64url(json.dumps(claims, separators=(",", ":")).encode())
    message = b".".join((header, body))
    signature = base64url(hmac.digest(secret.encode(), message, "sha256"))
    return b".".join((message, signature)).decode()


def main() -> None:
    env_path = Path(__file__).with_name(".env")
    database_roles = {
        "LOCAL_SUPABASE_APP_PASSWORD": secrets.token_hex(24),
        "LOCAL_SUPABASE_MIGRATOR_PASSWORD": secrets.token_hex(24),
    }
    jwt_secret = secrets.token_hex(32)
    issued_at = int(time.time())
    values = {
        "LOCAL_SUPABASE_DB_PASSWORD": secrets.token_hex(24),
        "LOCAL_SUPABASE_JWT_SECRET": jwt_secret,
        "LOCAL_SUPABASE_ANON_KEY": role_token("anon", jwt_secret, issued_at),
        "LOCAL_SUPABASE_SERVICE_ROLE_KEY": role_token("service_role", jwt_secret, issued_at),
        "LOCAL_SUPABASE_META_CRYPTO_KEY": secrets.token_hex(32),
        **database_roles,
    }

    try:
        file_descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with env_path.open("a+", encoding="utf-8") as env_file:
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
    main()
