from datetime import timedelta
from typing import Final

from botocore.client import BaseClient

from crawlio.adapters.aws.client_config import (
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
)
from crawlio.ports.deadline import InvocationDeadline
from crawlio.ports.errors import TransientError

BATCH_RESPONSE_ALLOWANCE: Final = timedelta(seconds=3)
INVOCATION_RESERVE: Final = (
    timedelta(seconds=CONNECT_TIMEOUT_SECONDS + READ_TIMEOUT_SECONDS)
    + BATCH_RESPONSE_ALLOWANCE
)
DEADLINE_OPERATION: Final = "deadline"
BEFORE_SEND_EVENT: Final = "before-send"
EVERY_CALL_BEFORE_SEND: Final = f"{BEFORE_SEND_EVENT}.*.*"


class DeadlineGuard:
    def __init__(
        self,
        deadline: InvocationDeadline,
        reserve: timedelta = INVOCATION_RESERVE,
    ) -> None:
        self._deadline = deadline
        self._reserve = reserve

    def register(self, client: BaseClient) -> None:
        client.meta.events.register_first(
            EVERY_CALL_BEFORE_SEND, self._block_when_short
        )

    def _block_when_short(self, event_name: str, **_event: object) -> None:
        if self._deadline.remaining() < self._reserve:
            blocked_call = event_name.removeprefix(f"{BEFORE_SEND_EVENT}.")
            raise TransientError(DEADLINE_OPERATION, blocked_call)
