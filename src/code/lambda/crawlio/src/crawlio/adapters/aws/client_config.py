from collections.abc import Mapping
from datetime import timedelta
from typing import Final

from botocore.config import Config

RETRY_MODE: Final = "standard"
ATTEMPTS_PER_CALL: Final = 6
CONNECT_TIMEOUT_SECONDS: Final = 2.0
READ_TIMEOUT_SECONDS: Final = 20.0


class ClientConfig(Config):
    retries: Mapping[str, object]
    connect_timeout: float
    read_timeout: float


def client_config(remaining: timedelta | None = None) -> ClientConfig:
    connect_timeout = CONNECT_TIMEOUT_SECONDS
    read_timeout = READ_TIMEOUT_SECONDS

    if remaining is not None:
        remaining_seconds = remaining.total_seconds()

        if remaining_seconds <= 0:
            raise ValueError(f"remaining must be positive, got {remaining}")

        connect_timeout = min(connect_timeout, remaining_seconds)
        read_timeout = min(read_timeout, remaining_seconds)

    return ClientConfig(
        retries={"mode": RETRY_MODE, "total_max_attempts": ATTEMPTS_PER_CALL},
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )
