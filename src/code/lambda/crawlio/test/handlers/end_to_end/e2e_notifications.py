from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import count

from crawlio.domain.identity import ObjectKey, ObjectVersion

from ..sqs_fixtures import (
    FIRST_DELIVERY,
    created_notification,
    eventbridge_created_notification,
    eventbridge_removed_notification,
    removed_notification,
    sns_notification,
    sqs_record,
)


class Wrap(StrEnum):
    DIRECT = "direct"
    SNS = "sns"
    EVENTBRIDGE = "eventbridge"


@dataclass(frozen=True, slots=True)
class S3Write:
    key: ObjectKey
    version: ObjectVersion | None
    sequencer: str

    @property
    def is_removal(self) -> bool:
        return self.version is None

    @property
    def notified_version(self) -> ObjectVersion:
        if self.version is None:
            raise ValueError(f"removal of {self.key} has no object version")

        return replace(self.version, sequencer=self.sequencer)


@dataclass(frozen=True, slots=True)
class SqsMessage:
    message_id: str
    body: str
    receive_count: int = FIRST_DELIVERY

    @property
    def redelivered(self) -> SqsMessage:
        return replace(self, receive_count=self.receive_count + 1)

    @property
    def record(self) -> dict[str, object]:
        return sqs_record(self.message_id, self.body, receive_count=self.receive_count)


Deliverable = S3Write | SqsMessage


class SequencerClock:
    def __init__(self) -> None:
        self._numbers = count(1)

    def next_sequencer(self) -> str:
        return f"{next(self._numbers):016X}"


class MessageIds:
    def __init__(self) -> None:
        self._numbers = count(1)

    def next_id(self) -> str:
        return f"message-{next(self._numbers)}"


def notification_body(write: S3Write, wrap: Wrap) -> str:
    match wrap:
        case Wrap.DIRECT:
            return _direct_body(write)
        case Wrap.SNS:
            return sns_notification(_direct_body(write))
        case Wrap.EVENTBRIDGE:
            return _eventbridge_body(write)


def sqs_event_of(messages: Sequence[SqsMessage]) -> dict[str, object]:
    return {"Records": [message.record for message in messages]}


def _direct_body(write: S3Write) -> str:
    if write.is_removal:
        return removed_notification(write.key)

    return created_notification(write.notified_version)


def _eventbridge_body(write: S3Write) -> str:
    if write.is_removal:
        return eventbridge_removed_notification(write.key)

    return eventbridge_created_notification(write.notified_version)
