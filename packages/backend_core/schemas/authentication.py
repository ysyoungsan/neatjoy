from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID


AssuranceLevel = Literal["aal1", "aal2"]


@dataclass(frozen=True)
class VerifiedIdentity:
    """Verified sign-in information for one request, before NeatJoy authorisation."""

    auth_user_id: UUID
    email: str = field(repr=False)
    assurance_level: AssuranceLevel
    authentication_methods: frozenset[str]
