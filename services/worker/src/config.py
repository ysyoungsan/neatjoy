import os
from dataclasses import dataclass, field, fields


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


@dataclass(frozen=True)
class WorkerConfig:

    openai_api_key: str = field(repr=False)
    poll_interval_seconds: int = 30
    recovery_budget: RecoveryBudgetConfig = field(default_factory=RecoveryBudgetConfig)

    @classmethod
    def from_env(cls) -> "WorkerConfig":

        openai_api_key = os.getenv("OPENAI_API_KEY", "").strip()

        if not openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required")

        poll_interval_seconds = int(
            os.getenv("WORKER_POLL_INTERVAL_SECONDS", "30")
        )

        if poll_interval_seconds <= 0:
            raise ValueError(
                "WORKER_POLL_INTERVAL_SECONDS must be positive"
            )

        return cls(
            openai_api_key=openai_api_key,
            poll_interval_seconds=poll_interval_seconds,
            recovery_budget=RecoveryBudgetConfig.from_env(),
        )
