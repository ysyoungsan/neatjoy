import os
from typing import Self

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, PositiveInt, SecretStr, field_validator


class Config:
    API_TITLE = "API Service"
    API_VERSION = "v1"
    APPROVAL_MAX_REQUEST_BYTES = 4 * 1024
    SIGN_IN_MAX_REQUEST_BYTES = 4 * 1024
    CONVERSATION_MAX_REQUEST_BYTES = 64 * 1024


class GuestSessionConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    idle_timeout_seconds: PositiveInt
    cookie_secure: bool

    @classmethod
    def from_env(cls) -> Self:
        return cls.model_validate({
            "idle_timeout_seconds": os.getenv("GUEST_SESSION_IDLE_TIMEOUT_SECONDS", "86400"),
            "cookie_secure": os.getenv("GUEST_SESSION_COOKIE_SECURE", "true"),
        })


class SupabaseAuthConfig(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    url: AnyHttpUrl
    anon_key: SecretStr = Field(min_length=1)
    issuer: AnyHttpUrl
    timeout_seconds: PositiveInt

    @field_validator("url", "issuer")
    @classmethod
    def validate_url(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("Supabase URLs must not include credentials, query strings or fragments")
        return url

    @classmethod
    def from_env(cls) -> Self | None:
        url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        key = os.getenv("SUPABASE_ANON_KEY", "").strip()
        issuer = os.getenv("SUPABASE_JWT_ISSUER", "").strip()
        if not (url or key or issuer):
            return None  # Allow the standalone health endpoints without Supabase.
        if not url or not key:
            raise ValueError("Set SUPABASE_URL and SUPABASE_ANON_KEY together")

        return cls.model_validate({
            "url": url,
            "anon_key": key,
            "issuer": issuer or f"{url}/auth/v1",
            "timeout_seconds": os.getenv("SUPABASE_AUTH_TIMEOUT_SECONDS", "5"),
        })
