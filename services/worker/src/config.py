
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class WorkerConfig:

    openai_api_key: str = field(repr=False)
    poll_interval_seconds: int = 30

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
        )