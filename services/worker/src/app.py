"""Validate Worker configuration before starting any work."""

import sys

from .config import WorkerConfig


def main() -> int:
    try:
        WorkerConfig.from_env(require_openai_key=False)
    except ValueError as error:
        print(f"Invalid Worker configuration. {error}", file=sys.stderr)
        return 1

    print("Worker configuration validated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
