"""Generate credentials for a fresh local Supabase database."""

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
    jwt_secret = secrets.token_hex(32)
    issued_at = int(time.time())
    values = {
        "LOCAL_SUPABASE_DB_PASSWORD": secrets.token_hex(24),
        "LOCAL_SUPABASE_JWT_SECRET": jwt_secret,
        "LOCAL_SUPABASE_ANON_KEY": role_token("anon", jwt_secret, issued_at),
        "LOCAL_SUPABASE_SERVICE_ROLE_KEY": role_token("service_role", jwt_secret, issued_at),
        "LOCAL_SUPABASE_META_CRYPTO_KEY": secrets.token_hex(32),
    }

    try:
        file_descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("Keeping existing infra/local/.env")
        return

    with os.fdopen(file_descriptor, "w", encoding="utf-8") as env_file:
        env_file.writelines(f"{name}={value}\n" for name, value in values.items())
    print("Created infra/local/.env")


if __name__ == "__main__":
    main()
