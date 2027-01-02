import os
from dataclasses import dataclass, field, fields

from backend_core.config import MessagingConfig


@dataclass(frozen=True)
class RecoveryBudgetConfig:
    """Worker-wide limits; Step execution retries use pinned RecoveryConfig.

    A zero maximum disables that automatic recovery category. Delays are
    minimum delays for future scheduling, not evidence of eligibility.
    """

    claim_max_retries: int = 3
    claim_retry_delay_seconds: int = 15
    reconciliation_max_attempts: int = 3
    reconciliation_delay_seconds: int = 30

    def __post_init__(self) -> None:
        for setting in fields(self):
            value = getattr(self, setting.name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{setting.name} must be a non-negative integer")

    @classmethod
    def from_env(cls) -> "RecoveryBudgetConfig":
        values = {}
        for setting in fields(cls):
            env_name = f"WORKER_{setting.name.upper()}"
            try:
                value = int(os.getenv(env_name, str(setting.default)))
            except ValueError as exc:
                raise ValueError(f"{env_name} must be a non-negative integer") from exc
            if value < 0:
                raise ValueError(f"{env_name} must be a non-negative integer")
            values[setting.name] = value
        return cls(**values)


_POSITIVE_SETTINGS = (
    "poll_interval_seconds",
    "poll_batch_size",
    "lease_duration_seconds",
    "renewal_interval_seconds",
    "database_timeout_seconds",
    "lifecycle_timeout_seconds",
)


@dataclass(frozen=True)
class WorkerConfig:

    openai_api_key: str = field(repr=False)
    poll_interval_seconds: int = 30
    recovery_budget: RecoveryBudgetConfig = field(default_factory=RecoveryBudgetConfig)
    lease_duration_seconds: int = 60
    renewal_interval_seconds: int = 15
    database_timeout_seconds: int = 5
    lifecycle_timeout_seconds: int = 10
    poll_batch_size: int = 50
    messaging: MessagingConfig = field(default_factory=MessagingConfig)

    def __post_init__(self) -> None:
        for name in _POSITIVE_SETTINGS:
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"WORKER_{name.upper()} must be positive and an integer")
        if self.renewal_interval_seconds + self.database_timeout_seconds >= self.lease_duration_seconds:
            raise ValueError(
                "WORKER_LEASE_DURATION_SECONDS must exceed the sum of "
                "WORKER_RENEWAL_INTERVAL_SECONDS and WORKER_DATABASE_TIMEOUT_SECONDS"
            )

    @classmethod
    def from_env(cls, *, require_openai_key: bool = True) -> "WorkerConfig":
        openai_api_key = os.getenv("OPENAI_API_KEY", "").strip()

        if require_openai_key and not openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required")

        overrides = {}
        for name in _POSITIVE_SETTINGS:
            env_name = f"WORKER_{name.upper()}"
            value = os.getenv(env_name)
            if value is not None:
                try:
                    overrides[name] = int(value)
                except ValueError:
                    raise ValueError(f"{env_name} must be positive and an integer") from None

        return cls(
            openai_api_key=openai_api_key,
            recovery_budget=RecoveryBudgetConfig.from_env(),
            messaging=MessagingConfig.from_env(),
            **overrides,
        )
