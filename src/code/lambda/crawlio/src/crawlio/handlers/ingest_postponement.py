import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from crawlio.handlers.queue_visibility import QueueVisibilities
from crawlio.handlers.visibility_backoff import RetryBackoff
from crawlio.ports.message_visibility import NO_DELAY, MessageHandle

__all__ = [
    "Delivery",
    "IngestPostponement",
    "PostponementReport",
    "RecordVerdict",
]

RECEIPT_HANDLE_FIELD = "receiptHandle"
ATTRIBUTES_FIELD = "attributes"
RECEIVE_COUNT_ATTRIBUTE = "ApproximateReceiveCount"
QUEUE_ARN_FIELD = "eventSourceARN"
UNUSABLE_DELIVERY_MESSAGE = "ingest postponement skipped: unusable delivery details"
POSTPONEMENT_FAILED_MESSAGE = "ingest postponement failed for queue"
UNPOSTPONED_MESSAGE = "queue did not confirm the ingest postponement"

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Delivery:
    queue_arn: str
    handle: MessageHandle

    @classmethod
    def read(cls, raw: Mapping[str, object]) -> Delivery | None:
        queue_arn = raw.get(QUEUE_ARN_FIELD)
        receipt_handle = raw.get(RECEIPT_HANDLE_FIELD)
        if not isinstance(queue_arn, str) or not isinstance(receipt_handle, str):
            return None
        handle = cls._handle_of(receipt_handle, raw.get(ATTRIBUTES_FIELD))
        if handle is None:
            return None

        return cls(queue_arn, handle)

    @staticmethod
    def _handle_of(receipt_handle: str, attributes: object) -> MessageHandle | None:
        if not isinstance(attributes, Mapping):
            return None
        receive_count = attributes.get(RECEIVE_COUNT_ATTRIBUTE)
        if not isinstance(receive_count, str):
            return None
        try:
            return MessageHandle(receipt_handle, int(receive_count))
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class RecordVerdict:
    message_id: str
    delivery: Delivery | None
    is_retried: bool
    is_busy: bool
    is_poisoned: bool

    @property
    def wants_postponement(self) -> bool:
        return self.is_retried or self.is_busy

    @property
    def is_failed_only_by_poison(self) -> bool:
        return self.is_poisoned and not self.wants_postponement


@dataclass(frozen=True, slots=True)
class PostponementReport:
    postponed: int
    poisoned: int


@dataclass(frozen=True, slots=True)
class PostponementRequest:
    message_id: str
    queue_arn: str
    handle: MessageHandle
    delay: timedelta


@dataclass(frozen=True, slots=True)
class PostponementPlan:
    requests: tuple[PostponementRequest, ...]
    unusable_message_ids: tuple[str, ...]


class PostponementPlanner:
    def __init__(self, backoff: RetryBackoff, lease: timedelta) -> None:
        self._backoff = backoff
        self._lease = lease

    def plan(self, verdicts: Iterable[RecordVerdict]) -> PostponementPlan:
        requests: list[PostponementRequest] = []
        unusable_message_ids: list[str] = []
        for verdict in verdicts:
            if not verdict.wants_postponement:
                continue
            if verdict.delivery is None:
                unusable_message_ids.append(verdict.message_id)
            else:
                requests.append(self._request_for(verdict, verdict.delivery))

        return PostponementPlan(tuple(requests), tuple(unusable_message_ids))

    def _request_for(
        self, verdict: RecordVerdict, delivery: Delivery
    ) -> PostponementRequest:
        return PostponementRequest(
            verdict.message_id,
            delivery.queue_arn,
            delivery.handle,
            self._delay_for(verdict, delivery.handle),
        )

    def _delay_for(self, verdict: RecordVerdict, handle: MessageHandle) -> timedelta:
        backoff = (
            self._backoff.delay_for(handle.receive_count)
            if verdict.is_retried
            else NO_DELAY
        )
        lease = self._lease if verdict.is_busy else NO_DELAY

        return max(backoff, lease)


class QueuePostponer:
    def __init__(self, queues: QueueVisibilities) -> None:
        self._queues = queues

    def postpone(self, requests: Sequence[PostponementRequest]) -> int:
        return sum(
            self._postpone_on(queue_arn, queue_requests)
            for queue_arn, queue_requests in self._grouped_by_queue(requests).items()
        )

    @staticmethod
    def _grouped_by_queue(
        requests: Sequence[PostponementRequest],
    ) -> dict[str, list[PostponementRequest]]:
        groups: dict[str, list[PostponementRequest]] = {}
        for request in requests:
            groups.setdefault(request.queue_arn, []).append(request)

        return groups

    def _postpone_on(
        self, queue_arn: str, requests: Sequence[PostponementRequest]
    ) -> int:
        delays = {request.handle: request.delay for request in requests}
        try:
            unpostponed = self._queues.visibility_for(queue_arn).postpone(delays)
        except Exception as error:
            LOGGER.warning(
                POSTPONEMENT_FAILED_MESSAGE,
                extra={
                    "queue_arn": queue_arn,
                    "message_ids": _message_ids_of(requests),
                    "error": str(error),
                },
                exc_info=error,
            )
            return 0
        refused = [request for request in requests if request.handle in unpostponed]
        self._warn_about(queue_arn, refused)

        return len(requests) - len(refused)

    @staticmethod
    def _warn_about(queue_arn: str, refused: Sequence[PostponementRequest]) -> None:
        if refused:
            LOGGER.warning(
                UNPOSTPONED_MESSAGE,
                extra={
                    "queue_arn": queue_arn,
                    "message_ids": _message_ids_of(refused),
                },
            )


class IngestPostponement:
    def __init__(
        self, queues: QueueVisibilities, backoff: RetryBackoff, lease: timedelta
    ) -> None:
        self._planner = PostponementPlanner(backoff, lease)
        self._postponer = QueuePostponer(queues)

    def postpone(self, verdicts: Sequence[RecordVerdict]) -> PostponementReport:
        plan = self._planner.plan(verdicts)
        self._warn_about_unusable(plan.unusable_message_ids)
        postponed = self._postponer.postpone(plan.requests)
        poisoned = sum(verdict.is_failed_only_by_poison for verdict in verdicts)

        return PostponementReport(postponed, poisoned)

    @staticmethod
    def _warn_about_unusable(message_ids: Sequence[str]) -> None:
        if message_ids:
            LOGGER.warning(
                UNUSABLE_DELIVERY_MESSAGE, extra={"message_ids": list(message_ids)}
            )


def _message_ids_of(requests: Iterable[PostponementRequest]) -> list[str]:
    return [request.message_id for request in requests]
