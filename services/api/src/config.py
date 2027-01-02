import os
from sys import maxsize
from threading import TIMEOUT_MAX
from typing import Self

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, PositiveInt, SecretStr, field_validator, model_validator


class Config:
    API_TITLE = "API Service"
    API_VERSION = "v1"
    APPROVAL_MAX_REQUEST_BYTES = 4 * 1024
    SIGN_IN_MAX_REQUEST_BYTES = 4 * 1024
    CONVERSATION_MAX_REQUEST_BYTES = 64 * 1024


class TicketEventConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    poll_interval_seconds: int = Field(30, alias="API_EVENT_POLL_INTERVAL_SECONDS", ge=1, le=int(TIMEOUT_MAX))
    # PostgreSQL accepts timeouts in signed 32-bit milliseconds.
    database_timeout_seconds: int = Field(5, alias="API_EVENT_DATABASE_TIMEOUT_SECONDS", ge=1, le=2_147_483)
    heartbeat_seconds: int = Field(15, alias="SSE_HEARTBEAT_SECONDS", ge=1, le=int(TIMEOUT_MAX))
    connection_timeout_seconds: int = Field(300, alias="SSE_CONNECTION_TIMEOUT_SECONDS", ge=1, le=int(TIMEOUT_MAX))
    queue_size: PositiveInt = Field(50, alias="SSE_QUEUE_SIZE", le=maxsize)

    @model_validator(mode="after")
    def check_heartbeat(self) -> Self:
        if self.heartbeat_seconds >= self.connection_timeout_seconds:
            raise ValueError("SSE_HEARTBEAT_SECONDS must be less than SSE_CONNECTION_TIMEOUT_SECONDS")
        return self

    @classmethod
    def from_env(cls) -> Self:
        return cls.model_validate({
            field.alias: os.environ[field.alias]
            for field in cls.model_fields.values() if field.alias in os.environ
        })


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


class JoyConfig(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    api_key: SecretStr = Field(min_length=1, repr=False)
    model: str = Field(pattern=r"^\S+$")
    history_limit: PositiveInt
    booking_history_page_size: int = Field(ge=1, le=100)
    timeout_seconds: PositiveInt
    max_output_tokens: PositiveInt
    max_turns: int = Field(ge=2)
    max_retries: int = Field(ge=0)
    tracing_disabled: bool
    trace_include_sensitive_data: bool
    store: bool

    @classmethod
    def from_env(cls) -> Self | None:
        key = os.getenv("OPENAI_API_KEY", "").strip()
        model = os.getenv("JOY_MODEL", "").strip()
        if not key and not model:
            return None
        if not key or not model:
            raise ValueError("Set OPENAI_API_KEY and JOY_MODEL together")

        return cls.model_validate({
            "api_key": key,
            "model": model,
            "history_limit": os.getenv("JOY_HISTORY_LIMIT", "20"),
            "booking_history_page_size": os.getenv("JOY_BOOKING_HISTORY_PAGE_SIZE", "5"),
            "timeout_seconds": os.getenv("JOY_TIMEOUT_SECONDS", "30"),
            "max_output_tokens": os.getenv("JOY_MAX_OUTPUT_TOKENS", "1024"),
            "max_turns": os.getenv("JOY_MAX_TURNS", "8"),
            "max_retries": os.getenv("JOY_MAX_RETRIES", "0"),
            "tracing_disabled": os.getenv("JOY_TRACING_DISABLED", "true"),
            "trace_include_sensitive_data": os.getenv("JOY_TRACE_INCLUDE_SENSITIVE_DATA", "false"),
            "store": os.getenv("JOY_STORE", "false"),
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
