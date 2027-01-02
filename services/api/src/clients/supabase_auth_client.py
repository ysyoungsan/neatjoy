import base64
import re
import time
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from backend_core.schemas.authentication import AssuranceLevel, VerifiedIdentity
from src.config import SupabaseAuthConfig


class InvalidAccessToken(Exception):
    """The caller has no valid, verified email identity."""


class SupabaseAuthUnavailable(Exception):
    """Supabase could not complete verification."""


class _User(BaseModel):
    id: UUID
    email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+$")
    email_confirmed_at: AwareDatetime | None = None
    is_anonymous: bool


class _AuthenticationMethod(BaseModel):
    method: str = Field(min_length=1)


class _Claims(BaseModel):
    sub: UUID
    iss: str
    aud: Literal["authenticated"]
    role: Literal["authenticated"]
    is_anonymous: bool
    exp: int
    aal: AssuranceLevel
    amr: list[_AuthenticationMethod] = Field(min_length=1)


class SupabaseAuthClient:
    """Verify access tokens with Supabase without storing any user's session."""

    _TOKEN = re.compile(r"[A-Za-z0-9_-]+\.([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+")
    _MAX_TOKEN_LENGTH = 16_384
    _MAX_RESPONSE_BYTES = 65_536

    def __init__(self, config: SupabaseAuthConfig, *, transport: httpx.BaseTransport | None = None):
        self._issuer = str(config.issuer)
        self._url = f"{str(config.url).rstrip('/')}/auth/v1/user"
        self._timeout_seconds = config.timeout_seconds
        self._client = httpx.Client(
            headers={"apikey": config.anon_key.get_secret_value(), "Accept-Encoding": "identity"},
            # Reuse connections across requests, never a user's cookies.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            timeout=self._timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def verify_token(self, access_token: str) -> VerifiedIdentity:
        if not isinstance(access_token, str) or len(access_token) > self._MAX_TOKEN_LENGTH:
            raise InvalidAccessToken
        match = self._TOKEN.fullmatch(access_token)
        if not match:
            raise InvalidAccessToken

        user = self._get_user(access_token)
        if user.is_anonymous or not user.email or not user.email_confirmed_at:
            raise InvalidAccessToken

        # /user verified this exact token. Only its claims describe this session's MFA.
        claims = self._read_claims(match.group(1))
        if claims.is_anonymous or claims.sub != user.id:
            raise InvalidAccessToken
        if claims.iss != self._issuer or claims.exp <= time.time():
            raise InvalidAccessToken

        return VerifiedIdentity(
            auth_user_id=user.id,
            email=user.email,
            assurance_level=claims.aal,
            authentication_methods=frozenset(entry.method for entry in claims.amr),
            expires_at=claims.exp,
        )

    @staticmethod
    def _read_claims(payload: str) -> _Claims:
        try:
            decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
            return _Claims.model_validate_json(decoded, strict=True)
        except ValueError:
            raise InvalidAccessToken from None

    def _get_user(self, access_token: str) -> _User:
        headers = {"Authorization": f"Bearer {access_token}"}
        deadline = time.monotonic() + self._timeout_seconds
        try:
            with self._client.stream("GET", self._url, headers=headers) as response:
                if response.status_code in (400, 401, 403):
                    raise InvalidAccessToken
                if response.status_code != 200:
                    raise SupabaseAuthUnavailable

                body = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() > deadline or len(body) + len(chunk) > self._MAX_RESPONSE_BYTES:
                        raise SupabaseAuthUnavailable
                    body.extend(chunk)
                return _User.model_validate_json(body, strict=True)
        except (httpx.HTTPError, ValidationError):
            raise SupabaseAuthUnavailable from None
