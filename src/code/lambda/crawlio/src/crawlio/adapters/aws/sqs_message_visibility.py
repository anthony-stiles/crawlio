import logging
from collections.abc import Mapping
from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from crawlio.ports.errors import TransientError
from crawlio.ports.message_visibility import MessageHandle, bounded_postponement

if TYPE_CHECKING:
    from collections.abc import Sequence

    from mypy_boto3_sqs import SQSClient
    from mypy_boto3_sqs.type_defs import (
        ChangeMessageVisibilityBatchRequestEntryTypeDef,
        ChangeMessageVisibilityBatchResultTypeDef,
    )

MAX_ENTRIES_PER_REQUEST = 10
ONE_SECOND = timedelta(seconds=1)
UNKNOWN_ERROR_CODE = "Unknown"

LOGGER = logging.getLogger(__name__)


class SqsMessageVisibility:
    def __init__(self, client: SQSClient, queue_url: str) -> None:
        self._client = client
        self._queue_url = queue_url

    def postpone(
        self, delays: Mapping[MessageHandle, timedelta]
    ) -> frozenset[MessageHandle]:
        timeouts = {
            handle: visibility_timeout_of(delay) for handle, delay in delays.items()
        }
        unpostponed: set[MessageHandle] = set()
        for chunk in batched(timeouts.items(), MAX_ENTRIES_PER_REQUEST, strict=False):
            unpostponed |= self._postpone_chunk(chunk)

        return frozenset(unpostponed)

    def _postpone_chunk(
        self, chunk: Sequence[tuple[MessageHandle, int]]
    ) -> set[MessageHandle]:
        try:
            response = self._client.change_message_visibility_batch(
                QueueUrl=self._queue_url, Entries=request_entries_for(chunk)
            )
        except (ClientError, BotoCoreError, TransientError) as error:
            self._log_failed_request(error, len(chunk))

            return {handle for handle, _ in chunk}

        return unconfirmed_handles(chunk, response)

    def _log_failed_request(
        self, error: ClientError | BotoCoreError | TransientError, entry_count: int
    ) -> None:
        LOGGER.warning(
            "ChangeMessageVisibilityBatch request failed",
            extra={
                "error_code": error_code_of(error),
                "entry_count": entry_count,
                "queue_url": self._queue_url,
            },
        )


def visibility_timeout_of(delay: timedelta) -> int:
    return -(-bounded_postponement(delay) // ONE_SECOND)


def request_entries_for(
    chunk: Sequence[tuple[MessageHandle, int]],
) -> list[ChangeMessageVisibilityBatchRequestEntryTypeDef]:
    return [
        {
            "Id": str(position),
            "ReceiptHandle": handle.receipt_handle,
            "VisibilityTimeout": timeout,
        }
        for position, (handle, timeout) in enumerate(chunk)
    ]


def unconfirmed_handles(
    chunk: Sequence[tuple[MessageHandle, int]],
    response: ChangeMessageVisibilityBatchResultTypeDef,
) -> set[MessageHandle]:
    confirmed_ids = {entry["Id"] for entry in response.get("Successful", [])}

    return {
        handle
        for position, (handle, _) in enumerate(chunk)
        if str(position) not in confirmed_ids
    }


def error_code_of(error: ClientError | BotoCoreError | TransientError) -> str:
    if isinstance(error, ClientError):
        return error.response.get("Error", {}).get("Code", UNKNOWN_ERROR_CODE)
    if isinstance(error, TransientError):
        return error.error_code

    return type(error).__name__
