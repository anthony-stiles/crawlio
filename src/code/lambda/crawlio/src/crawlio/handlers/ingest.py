import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict

from crawlio.adapters.aws.s3_notifications import (
    NotificationDecodeError,
    S3NotificationDecoder,
)
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.domain.object_events import ObjectEvent
from crawlio.handlers.ingest_postponement import (
    Delivery,
    IngestPostponement,
    PostponementReport,
    RecordVerdict,
)
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME, LambdaContext
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.handlers.visibility_backoff import RetryBackoff

__all__ = [
    "BatchItemFailure",
    "BatchResponse",
    "IngestEventError",
    "SqsBatchIngest",
    "handler",
]

RECORDS_FIELD = "Records"
MESSAGE_ID_FIELD = "messageId"
BODY_FIELD = "body"
UNDECODABLE_MESSAGE = "undecodable notification"
DECODER_FAILED_MESSAGE = "notification decoder failed"
BATCH_FAILED_MESSAGE = "ingest batch failed"
MISSING_OUTCOME_MESSAGE = "ingest returned no outcome for a record"
BATCH_HANDLED_MESSAGE = "ingest batch handled"
MISSING_BODY_ERROR = "record body is missing or not a string"

LOGGER = logging.getLogger(__name__)

Outcomes = Mapping[ObjectEvent, IngestOutcome]


class IngestEventError(ValueError):
    pass


class BatchItemFailure(TypedDict):
    itemIdentifier: str


class BatchResponse(TypedDict):
    batchItemFailures: list[BatchItemFailure]


@dataclass(frozen=True, slots=True)
class _SqsRecord:
    message_id: str
    body: str | None
    delivery: Delivery | None

    @classmethod
    def all_of(cls, event: object) -> tuple[_SqsRecord, ...]:
        if not isinstance(event, Mapping):
            raise IngestEventError("event must be a mapping")
        raw_records = event.get(RECORDS_FIELD)
        if not isinstance(raw_records, list):
            raise IngestEventError(f"event must hold a list of {RECORDS_FIELD}")

        return tuple(
            cls._read(raw, position) for position, raw in enumerate(raw_records)
        )

    @classmethod
    def _read(cls, raw: object, position: int) -> _SqsRecord:
        where = f"{RECORDS_FIELD}[{position}]"
        if not isinstance(raw, Mapping):
            raise IngestEventError(f"{where} is not a mapping")
        message_id = raw.get(MESSAGE_ID_FIELD)
        if not isinstance(message_id, str) or not message_id.strip():
            raise IngestEventError(
                f"{where}.{MESSAGE_ID_FIELD} must be a non-blank string"
            )
        body = raw.get(BODY_FIELD)

        return cls(
            message_id, body if isinstance(body, str) else None, Delivery.read(raw)
        )


@dataclass(frozen=True, slots=True)
class _DecodedRecord:
    message_id: str
    events: tuple[ObjectEvent, ...]
    delivery: Delivery | None

    def lacks_outcome(self, outcomes: Outcomes) -> bool:
        return any(event not in outcomes for event in self.events)

    def is_unfinished(self, outcomes: Outcomes) -> bool:
        return any(
            outcomes[event].disposition is not Disposition.TERMINAL
            for event in self.events
            if event in outcomes
        )

    def verdict(self, outcomes: Outcomes) -> RecordVerdict:
        answers = {outcomes[event] for event in self.events if event in outcomes}

        return RecordVerdict(
            message_id=self.message_id,
            delivery=self.delivery,
            is_retried=self.lacks_outcome(outcomes) or IngestOutcome.RETRY in answers,
            is_busy=IngestOutcome.BUSY in answers,
            is_poisoned=any(
                answer.disposition is Disposition.POISON for answer in answers
            ),
        )


@dataclass(frozen=True, slots=True)
class _DecodedBatch:
    records: tuple[_DecodedRecord, ...]

    @property
    def events(self) -> tuple[ObjectEvent, ...]:
        return tuple(event for record in self.records for event in record.events)

    def verdicts(self, outcomes: Outcomes) -> tuple[RecordVerdict, ...]:
        return tuple(record.verdict(outcomes) for record in self.records)

    def unanswered_message_ids(self, outcomes: Outcomes) -> list[str]:
        return [
            record.message_id
            for record in self.records
            if record.lacks_outcome(outcomes)
        ]

    def unfinished_message_ids(self, outcomes: Outcomes) -> list[str]:
        return [
            record.message_id
            for record in self.records
            if record.is_unfinished(outcomes)
        ]


class _BatchFailures:
    def __init__(self, records: Sequence[_SqsRecord]) -> None:
        self._message_ids = tuple(
            dict.fromkeys(record.message_id for record in records)
        )
        self._failed: set[str] = set()

    def __len__(self) -> int:
        return len(self._failed)

    def add_all(self, message_ids: Iterable[str]) -> None:
        self._failed.update(message_ids)

    def add_every_record(self) -> None:
        self._failed.update(self._message_ids)

    def response(self) -> BatchResponse:
        return {
            "batchItemFailures": [
                {"itemIdentifier": message_id}
                for message_id in self._message_ids
                if message_id in self._failed
            ]
        }


class _RecordDecoding:
    def __init__(self, decoder: S3NotificationDecoder) -> None:
        self._decoder = decoder

    def decode_all(
        self, records: Sequence[_SqsRecord], failures: _BatchFailures
    ) -> _DecodedBatch:
        decoded: list[_DecodedRecord] = []
        for record in records:
            events = self._decode(record)
            if events is None:
                failures.add_all([record.message_id])
            else:
                decoded.append(
                    _DecodedRecord(record.message_id, events, record.delivery)
                )

        return _DecodedBatch(tuple(decoded))

    def _decode(self, record: _SqsRecord) -> tuple[ObjectEvent, ...] | None:
        if record.body is None:
            self._warn(record.message_id, MISSING_BODY_ERROR)
            return None
        try:
            return self._decoder.decode(record.body, record.message_id)
        except NotificationDecodeError as error:
            self._warn(record.message_id, str(error))
        except Exception:
            LOGGER.exception(
                DECODER_FAILED_MESSAGE, extra={"message_id": record.message_id}
            )

        return None

    @staticmethod
    def _warn(message_id: str, error: str) -> None:
        LOGGER.warning(
            UNDECODABLE_MESSAGE, extra={"message_id": message_id, "error": error}
        )


@dataclass(frozen=True, slots=True)
class _BatchSummary:
    records: int
    events: int
    failures: int
    outcomes: Outcomes
    postponement: PostponementReport

    def log(self) -> None:
        LOGGER.info(
            BATCH_HANDLED_MESSAGE,
            extra={
                "records": self.records,
                "events": self.events,
                "failures": self.failures,
                "postponed": self.postponement.postponed,
                "poisoned": self.postponement.poisoned,
                "outcomes": self._outcome_counts(),
            },
        )

    def _outcome_counts(self) -> dict[str, int]:
        counts = Counter(outcome.value for outcome in self.outcomes.values())

        return dict(sorted(counts.items()))


class SqsBatchIngest:
    def __init__(
        self,
        runtime: CrawlioRuntime,
        decoder: S3NotificationDecoder | None = None,
        backoff: RetryBackoff | None = None,
    ) -> None:
        self._runtime = runtime
        self._decoding = _RecordDecoding(
            decoder if decoder is not None else S3NotificationDecoder()
        )
        self._postponement = IngestPostponement(
            runtime.queues,
            backoff if backoff is not None else RetryBackoff(),
            runtime.ingest_lease,
        )

    def handle(self, event: Mapping[str, object]) -> BatchResponse:
        self._runtime.start_invocation()
        records = _SqsRecord.all_of(event)
        failures = _BatchFailures(records)
        decoded = self._decoding.decode_all(records, failures)
        outcomes = self._ingest(decoded, len(records), failures)
        postponement = self._postponement.postpone(decoded.verdicts(outcomes))
        _BatchSummary(
            len(records), len(decoded.events), len(failures), outcomes, postponement
        ).log()

        return failures.response()

    def _ingest(
        self, decoded: _DecodedBatch, record_count: int, failures: _BatchFailures
    ) -> Outcomes:
        events = decoded.events
        if not events:
            return {}
        try:
            outcomes = self._runtime.ingest.handle_batch(events)
        except Exception:
            LOGGER.exception(BATCH_FAILED_MESSAGE, extra={"records": record_count})
            failures.add_every_record()
            return {}
        self._fail_unfinished(decoded, outcomes, failures)

        return outcomes

    @staticmethod
    def _fail_unfinished(
        decoded: _DecodedBatch, outcomes: Outcomes, failures: _BatchFailures
    ) -> None:
        unanswered = decoded.unanswered_message_ids(outcomes)
        for message_id in unanswered:
            LOGGER.warning(MISSING_OUTCOME_MESSAGE, extra={"message_id": message_id})
        failures.add_all(unanswered)
        failures.add_all(decoded.unfinished_message_ids(outcomes))


def handler(event: Mapping[str, object], context: LambdaContext) -> BatchResponse:
    return SqsBatchIngest(LAMBDA_RUNTIME.begin(context)).handle(event)
