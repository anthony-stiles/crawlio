import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from botocore.model import OperationModel
from botocore.stub import Stubber
from crawlio.adapters.aws.s3_notifications import S3NotificationDecoder
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.handlers.ingest import BatchResponse, SqsBatchIngest
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.queue_visibility import QueueArn, SqsQueueVisibilities
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.handlers.visibility_backoff import RetryBackoff
from crawlio.ports.errors import TransientError
from crawlio.ports.message_visibility import (
    MAXIMUM_POSTPONEMENT,
    NO_DELAY,
    MessageHandle,
    MessageVisibility,
)

from .aws_fixtures import new_session
from .runtime_fixtures import (
    CRAWLIO_VERSION,
    bootstrapping_config,
    inventory_key,
    new_memory_ports,
)
from .sqs_fixtures import (
    INGEST_QUEUE_ARN,
    created_notification,
    receipt_handle_for,
    s3_test_event_notification,
    sqs_event,
    sqs_record,
    sqs_record_with_raw_body,
    sqs_record_without_body,
)

if TYPE_CHECKING:
    from crawlio.handlers.queue_visibility import QueueVisibilities

HANDLERS_LOGGER = "crawlio.handlers"
BATCH_HANDLED_MESSAGE = "ingest batch handled"
AUDIT_QUEUE_ARN = "arn:aws:sqs:us-east-1:123456789012:example-audit"
REPLAY_QUEUE_ARN = "arn:aws:sqs:us-east-1:123456789012:example-replay"
NOT_JSON = "{not json"
RANDOM_SHARE = timedelta(seconds=7)
FIRST_RECEIPT = 1
TENTH_RECEIPT = 10
FIRST_CAP = timedelta(seconds=60)
LONGEST_CAP = timedelta(hours=1)
SHORT_LEASE = timedelta(minutes=3)
FIVE_MINUTES = timedelta(minutes=5)
ABSENT = object()
RETRY = IngestOutcome.RETRY
BUSY = IngestOutcome.BUSY
POISONED = IngestOutcome.POISONED
REGISTERED = IngestOutcome.REGISTERED

CAP_BY_RECEIVE_COUNT = [
    pytest.param(1, timedelta(seconds=60), id="first-receipt"),
    pytest.param(2, timedelta(seconds=120), id="second-receipt"),
    pytest.param(3, timedelta(seconds=240), id="third-receipt"),
    pytest.param(4, timedelta(seconds=480), id="fourth-receipt"),
    pytest.param(5, timedelta(seconds=960), id="fifth-receipt"),
    pytest.param(6, timedelta(seconds=1920), id="sixth-receipt"),
    pytest.param(7, LONGEST_CAP, id="first-receipt-at-the-longest-cap"),
    pytest.param(10, LONGEST_CAP, id="tenth-receipt"),
]
RECEIVE_COUNTS_AGAINST_THE_LEASE = [
    pytest.param(1, DEFAULT_LEASE, id="lease-outlasts-the-backoff"),
    pytest.param(5, DEFAULT_LEASE, id="lease-outlasts-the-fifth-backoff"),
    pytest.param(
        6,
        timedelta(seconds=1920) / 2 + RANDOM_SHARE,
        id="sixth-backoff-outlasts-the-lease",
    ),
    pytest.param(10, LONGEST_CAP / 2 + RANDOM_SHARE, id="tenth-backoff-outlasts-it"),
]
BUSY_RECEIVE_COUNTS = [
    pytest.param(1, id="first-receipt"),
    pytest.param(5, id="fifth-receipt"),
    pytest.param(TENTH_RECEIPT, id="tenth-receipt"),
]
OUTCOMES_THAT_LEAVE_THE_QUEUE_TO_REDELIVER = [
    pytest.param(outcome, id=outcome.value)
    for outcome in IngestOutcome
    if outcome not in (RETRY, BUSY)
]
EVERY_OUTCOME = [pytest.param(outcome, id=outcome.value) for outcome in IngestOutcome]
TERMINAL_OUTCOMES = [
    pytest.param(outcome, id=outcome.value)
    for outcome in IngestOutcome
    if outcome.disposition is Disposition.TERMINAL
]
UNREADABLE_RECORDS = [
    pytest.param(sqs_record("message-1", NOT_JSON), id="not-json"),
    pytest.param(
        sqs_record("message-1", '{"unexpected": true}'), id="unsupported-document"
    ),
    pytest.param(sqs_record_without_body("message-1"), id="missing-body"),
    pytest.param(sqs_record_with_raw_body("message-1", 42), id="number-body"),
]


def count_attribute(value: object) -> dict[str, object]:
    return {"attributes": {"ApproximateReceiveCount": value}}


UNUSABLE_DELIVERIES = [
    pytest.param({"receiptHandle": ABSENT}, id="missing-receipt-handle"),
    pytest.param({"receiptHandle": None}, id="null-receipt-handle"),
    pytest.param({"receiptHandle": 42}, id="numeric-receipt-handle"),
    pytest.param({"receiptHandle": "   "}, id="blank-receipt-handle"),
    pytest.param({"attributes": ABSENT}, id="missing-attributes"),
    pytest.param({"attributes": "none"}, id="attributes-that-are-not-a-mapping"),
    pytest.param({"attributes": {}}, id="missing-receive-count"),
    pytest.param(count_attribute(None), id="null-receive-count"),
    pytest.param(count_attribute(3), id="numeric-receive-count"),
    pytest.param(count_attribute("many"), id="non-numeric-receive-count"),
    pytest.param(count_attribute("0"), id="zero-receive-count"),
    pytest.param(count_attribute("-2"), id="negative-receive-count"),
    pytest.param(count_attribute("1.5"), id="fractional-receive-count"),
    pytest.param(count_attribute(""), id="empty-receive-count"),
    pytest.param({"eventSourceARN": ABSENT}, id="missing-queue-arn"),
    pytest.param({"eventSourceARN": None}, id="null-queue-arn"),
    pytest.param({"eventSourceARN": 7}, id="numeric-queue-arn"),
]
FAILURES_OF_A_QUEUE = [
    pytest.param(ValueError("not a queue arn"), id="value-error"),
    pytest.param(TransientError("sqs.GetQueueUrl", "RequestThrottled"), id="transient"),
    pytest.param(RuntimeError("unexpected"), id="unexpected"),
]
NON_EXISTENT_QUEUE_CODE = "AWS.SimpleQueueService.NonExistentQueue"
INGEST_QUEUE = QueueArn.parse(INGEST_QUEUE_ARN)
AUDIT_QUEUE = QueueArn.parse(AUDIT_QUEUE_ARN)
FIRST_BACKOFF_SECONDS = int((FIRST_CAP / 2 + RANDOM_SHARE).total_seconds())
LONGEST_BACKOFF_SECONDS = int((LONGEST_CAP / 2 + RANDOM_SHARE).total_seconds())
LEASE_SECONDS = int(DEFAULT_LEASE.total_seconds())
MAXIMUM_SECONDS = int(MAXIMUM_POSTPONEMENT.total_seconds())
RECEIVE_COUNTS_ACROSS_THE_CAP = [1, 7, 50, 999_999]
SHARED_RECEIPT_HANDLE = "handle-shared-by-two-records"
FIRST_OBJECT = inventory_key("first.parquet")
SECOND_OBJECT = inventory_key("second.parquet")
HUGE_RECEIVE_COUNTS = [
    pytest.param(999_999, id="six-digits"),
    pytest.param(2**31, id="beyond-thirty-two-bits"),
    pytest.param(10**20, id="beyond-sixty-four-bits"),
]
SPELLED_THREES = [
    pytest.param(" 3 ", id="surrounded-by-spaces"),
    pytest.param("+3", id="with-a-plus-sign"),
    pytest.param("003", id="with-leading-zeros"),
]
ODD_UNUSABLE_DELIVERIES = [
    pytest.param({"receiptHandle": ""}, id="empty-receipt-handle"),
    pytest.param(count_attribute(True), id="boolean-receive-count"),
    pytest.param(count_attribute(["1"]), id="list-receive-count"),
    pytest.param(count_attribute("+0"), id="plus-zero-receive-count"),
    pytest.param(count_attribute("-0"), id="minus-zero-receive-count"),
    pytest.param(count_attribute("0x10"), id="hexadecimal-receive-count"),
    pytest.param(count_attribute("1e3"), id="exponent-receive-count"),
    pytest.param(count_attribute("   "), id="blank-receive-count"),
    pytest.param(count_attribute("1 2"), id="receive-count-with-a-space-inside"),
]
NOT_QUEUE_ARNS = [
    pytest.param("", id="empty"),
    pytest.param("example-ingest", id="bare-queue-name"),
    pytest.param(
        f"arn:aws:sns:us-east-1:{INGEST_QUEUE.account}:example-topic", id="topic-arn"
    ),
    pytest.param(f"{INGEST_QUEUE_ARN}:extra", id="extra-segment"),
    pytest.param(f"arn:aws:sqs:us-east-1:{INGEST_QUEUE.account}:", id="missing-name"),
]


@dataclass(frozen=True, slots=True)
class ScriptedRecord:
    record: dict[str, object]
    answers: tuple[IngestOutcome | None, ...] = ()

    @property
    def message_id(self) -> str:
        return str(self.record["messageId"])

    def altered(self, changes: Mapping[str, object]) -> ScriptedRecord:
        merged = {**self.record, **changes}

        return replace(
            self,
            record={
                name: value for name, value in merged.items() if value is not ABSENT
            },
        )


def scripted(
    message_id: str,
    *answers: IngestOutcome | None,
    receive_count: int = FIRST_RECEIPT,
    queue_arn: str = INGEST_QUEUE_ARN,
) -> ScriptedRecord:
    versions = [
        ObjectVersion(inventory_key(f"{message_id}-{position}.parquet"), 128, "etag")
        for position in range(len(answers))
    ]
    body = created_notification(*versions)
    record = sqs_record(
        message_id, body, receive_count=receive_count, queue_arn=queue_arn
    )

    return ScriptedRecord(record, answers)


def unscripted(record: dict[str, object]) -> ScriptedRecord:
    return ScriptedRecord(record)


def handle_of(message_id: str, receive_count: int = FIRST_RECEIPT) -> MessageHandle:
    return MessageHandle(receipt_handle_for(message_id), receive_count)


def backoff_within(cap: timedelta) -> timedelta:
    return cap / 2 + RANDOM_SHARE


def failed_ids(response: BatchResponse) -> list[str]:
    return [failure["itemIdentifier"] for failure in response["batchItemFailures"]]


def extra_of(record: logging.LogRecord, name: str) -> object:
    return vars(record)[name]


def text_of(record: logging.LogRecord) -> str:
    return f"{record.getMessage()} {vars(record)}"


class ConstantShare:
    def __init__(self, share: timedelta) -> None:
        self._seconds = share.total_seconds()

    def uniform(self, a: float, b: float) -> float:
        return self._seconds


class ScriptedBatch:
    def __init__(
        self, deliveries: Sequence[ScriptedRecord], error: Exception | None = None
    ) -> None:
        self._answers = {
            delivery.message_id: delivery.answers for delivery in deliveries
        }
        self._error = error

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        if self._error is not None:
            raise self._error
        pending = {
            message_id: iter(answers) for message_id, answers in self._answers.items()
        }
        outcomes: dict[ObjectEvent, IngestOutcome] = {}
        for event in events:
            answer = next(pending[event.correlation_id])
            if answer is not None:
                outcomes[event] = answer

        return outcomes


class CrashingDecoder(S3NotificationDecoder):
    def __init__(self, crashing_message_id: str) -> None:
        self._crashing_message_id = crashing_message_id

    def decode(self, body: str, correlation_id: str) -> tuple[ObjectEvent, ...]:
        if correlation_id == self._crashing_message_id:
            raise RuntimeError("decoder bug")

        return super().decode(body, correlation_id)


@dataclass(frozen=True, slots=True)
class PostponeCall:
    queue_arn: str
    delays: Mapping[MessageHandle, timedelta]


class RecordingVisibility:
    def __init__(
        self, queue_arn: str, delegate: MessageVisibility, calls: list[PostponeCall]
    ) -> None:
        self._queue_arn = queue_arn
        self._delegate = delegate
        self._calls = calls

    def postpone(
        self, delays: Mapping[MessageHandle, timedelta]
    ) -> frozenset[MessageHandle]:
        self._calls.append(PostponeCall(self._queue_arn, dict(delays)))

        return self._delegate.postpone(delays)


class RecordingQueues:
    def __init__(self, delegate: MessageVisibility) -> None:
        self._delegate = delegate
        self.calls: list[PostponeCall] = []

    def visibility_for(self, queue_arn: str) -> MessageVisibility:
        return RecordingVisibility(queue_arn, self._delegate, self.calls)

    def calls_by_queue(self) -> dict[str, Mapping[MessageHandle, timedelta]]:
        return {call.queue_arn: call.delays for call in self.calls}


class FailingVisibility:
    def __init__(self, failure: Exception) -> None:
        self._failure = failure

    def postpone(
        self, delays: Mapping[MessageHandle, timedelta]
    ) -> frozenset[MessageHandle]:
        raise self._failure


class FaultyQueues:
    def __init__(
        self,
        delegate: MessageVisibility,
        unresolvable: Mapping[str, Exception] | None = None,
        unpostponable: Mapping[str, Exception] | None = None,
    ) -> None:
        self._delegate = delegate
        self._unresolvable = unresolvable or {}
        self._unpostponable = unpostponable or {}

    def visibility_for(self, queue_arn: str) -> MessageVisibility:
        if queue_arn in self._unresolvable:
            raise self._unresolvable[queue_arn]
        if queue_arn in self._unpostponable:
            return FailingVisibility(self._unpostponable[queue_arn])

        return self._delegate


class IngestLog:
    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO)
        self._caplog = caplog

    def warnings(self) -> list[logging.LogRecord]:
        return [
            record for record in self._records() if record.levelno == logging.WARNING
        ]

    def warnings_naming(self, message_id: str) -> list[logging.LogRecord]:
        return [record for record in self.warnings() if message_id in text_of(record)]

    def summary(self) -> logging.LogRecord:
        [record] = [
            record
            for record in self._records()
            if record.getMessage() == BATCH_HANDLED_MESSAGE
        ]

        return record

    def _records(self) -> list[logging.LogRecord]:
        return [
            record
            for record in self._caplog.records
            if record.name.startswith(HANDLERS_LOGGER)
        ]


def scripted_runtime(
    memory: InMemoryPorts,
    monkeypatch: pytest.MonkeyPatch,
    deliveries: Sequence[ScriptedRecord],
    queues: QueueVisibilities | None = None,
    error: Exception | None = None,
) -> CrawlioRuntime:
    ports = memory.ports()
    if queues is not None:
        ports = replace(ports, queues=queues)
    runtime = CrawlioRuntime(bootstrapping_config(), ports, False, CRAWLIO_VERSION)
    monkeypatch.setattr(
        runtime.ingest, "handle_batch", ScriptedBatch(deliveries, error)
    )

    return runtime


class IngestScenario:
    def __init__(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        *deliveries: ScriptedRecord,
        queues: QueueVisibilities | None = None,
        error: Exception | None = None,
        decoder: S3NotificationDecoder | None = None,
    ) -> None:
        self.memory = memory
        self.runtime = scripted_runtime(memory, monkeypatch, deliveries, queues, error)
        self._records = [delivery.record for delivery in deliveries]
        backoff = RetryBackoff(ConstantShare(RANDOM_SHARE))
        self._ingest = SqsBatchIngest(self.runtime, decoder, backoff=backoff)

    def run(self) -> BatchResponse:
        return self._ingest.handle(sqs_event(*self._records))

    def postponed(self) -> dict[MessageHandle, timedelta]:
        return dict(self.memory.visibility.postponements)


class ObjectOutcomes:
    def __init__(self, outcomes: Mapping[ObjectKey, IngestOutcome | None]) -> None:
        self._outcomes = outcomes

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        answers = {event: self._outcomes[event.key] for event in events}

        return {
            event: outcome for event, outcome in answers.items() if outcome is not None
        }


def object_record(
    message_id: str,
    key: ObjectKey,
    receipt_handle: str,
    receive_count: int = FIRST_RECEIPT,
) -> dict[str, object]:
    notification = created_notification(ObjectVersion(key, 128, "etag"))
    record = sqs_record(message_id, notification, receive_count=receive_count)

    return {**record, "receiptHandle": receipt_handle}


def handle_by_object(
    memory: InMemoryPorts,
    monkeypatch: pytest.MonkeyPatch,
    outcomes: Mapping[ObjectKey, IngestOutcome | None],
    *records: dict[str, object],
) -> BatchResponse:
    runtime = memory.runtime(bootstrapping_config())
    monkeypatch.setattr(runtime.ingest, "handle_batch", ObjectOutcomes(outcomes))
    backoff = RetryBackoff(ConstantShare(RANDOM_SHARE))

    return SqsBatchIngest(runtime, backoff=backoff).handle(sqs_event(*records))


def queue_url_of(queue: QueueArn) -> str:
    return f"https://sqs.example/{queue.account}/{queue.name}"


@dataclass(frozen=True, slots=True)
class Postponed:
    receipt_handle: str
    seconds: int


class StubbedSqs:
    def __init__(self) -> None:
        client = new_session().client("sqs")
        self.operation_names: list[str] = []
        client.meta.events.register("before-parameter-build", self._record_operation)
        self.stubber = Stubber(client)
        self.queues = SqsQueueVisibilities(client)

    def _record_operation(self, model: OperationModel, **_keywords: object) -> None:
        self.operation_names.append(model.name)

    def resolves(self, queue: QueueArn) -> None:
        self.stubber.add_response(
            "get_queue_url",
            {"QueueUrl": queue_url_of(queue)},
            {"QueueName": queue.name, "QueueOwnerAWSAccountId": queue.account},
        )

    def cannot_resolve(self) -> None:
        self.stubber.add_client_error(
            "get_queue_url", service_error_code=NON_EXISTENT_QUEUE_CODE
        )

    def confirms(
        self, queue: QueueArn, *entries: Postponed, refusing: Sequence[int] = ()
    ) -> None:
        positions = range(len(entries))
        self.stubber.add_response(
            "change_message_visibility_batch",
            {
                "Successful": [
                    {"Id": str(position)}
                    for position in positions
                    if position not in refusing
                ],
                "Failed": [
                    {
                        "Id": str(position),
                        "SenderFault": True,
                        "Code": "ReceiptHandleIsInvalid",
                    }
                    for position in positions
                    if position in refusing
                ],
            },
            self._request_of(queue, entries),
        )

    def fails_the_request(self, queue: QueueArn, *entries: Postponed) -> None:
        self.stubber.add_client_error(
            "change_message_visibility_batch",
            service_error_code="RequestThrottled",
            expected_params=self._request_of(queue, entries),
        )

    @staticmethod
    def _request_of(queue: QueueArn, entries: Sequence[Postponed]) -> dict[str, object]:
        return {
            "QueueUrl": queue_url_of(queue),
            "Entries": [
                {
                    "Id": str(position),
                    "ReceiptHandle": entry.receipt_handle,
                    "VisibilityTimeout": entry.seconds,
                }
                for position, entry in enumerate(entries)
            ],
        }


def postponement_of(message_id: str, seconds: int) -> Postponed:
    return Postponed(receipt_handle_for(message_id), seconds)


FAILING_MESSAGE_IDS = (
    "message-retry",
    "message-busy",
    "message-poisoned",
    "message-bad",
    "message-lost",
    "message-odd",
)
RESPONSE_OF_THE_MIXED_BATCH = json.dumps(
    {"batchItemFailures": [{"itemIdentifier": name} for name in FAILING_MESSAGE_IDS]}
)


def mixed_batch() -> tuple[ScriptedRecord, ...]:
    return (
        scripted("message-retry", RETRY),
        scripted("message-busy", BUSY, queue_arn=AUDIT_QUEUE_ARN),
        scripted("message-poisoned", POISONED),
        scripted("message-ok", REGISTERED),
        unscripted(sqs_record("message-bad", NOT_JSON)),
        scripted("message-lost", None, queue_arn=AUDIT_QUEUE_ARN),
        scripted("message-odd", RETRY).altered({"receiptHandle": ABSENT}),
    )


def refusing_every_handle(memory: InMemoryPorts) -> QueueVisibilities:
    memory.visibility.refuse(
        handle_of("message-retry"),
        handle_of("message-busy"),
        handle_of("message-lost"),
    )

    return memory.queues


def raising_on_every_queue(memory: InMemoryPorts) -> QueueVisibilities:
    failure = RuntimeError("postpone failed")

    return FaultyQueues(
        memory.visibility,
        unpostponable={INGEST_QUEUE_ARN: failure, AUDIT_QUEUE_ARN: failure},
    )


def failing_to_resolve_every_queue(memory: InMemoryPorts) -> QueueVisibilities:
    failure = TransientError("sqs.GetQueueUrl", "RequestThrottled")

    return FaultyQueues(
        memory.visibility,
        unresolvable={INGEST_QUEUE_ARN: failure, AUDIT_QUEUE_ARN: failure},
    )


POSTPONEMENT_BREAKERS = [
    pytest.param(refusing_every_handle, id="every-handle-refused"),
    pytest.param(raising_on_every_queue, id="every-postpone-call-raised"),
    pytest.param(failing_to_resolve_every_queue, id="no-queue-resolved"),
]


def response_text_of(
    memory: InMemoryPorts,
    monkeypatch: pytest.MonkeyPatch,
    queues: QueueVisibilities,
) -> str:
    scenario = IngestScenario(memory, monkeypatch, *mixed_batch(), queues=queues)

    return json.dumps(scenario.run())


@pytest.fixture
def sqs() -> Iterator[StubbedSqs]:
    stubbed = StubbedSqs()
    with stubbed.stubber:
        yield stubbed


@pytest.fixture
def memory() -> InMemoryPorts:
    return new_memory_ports()


@pytest.fixture
def ingest_log(caplog: pytest.LogCaptureFixture) -> IngestLog:
    return IngestLog(caplog)


class TestPostponementOfRetriedRecords:
    @pytest.mark.parametrize(("receive_count", "cap"), CAP_BY_RECEIVE_COUNT)
    def test_postpones_a_retried_record_by_the_backoff_for_its_receive_count(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        receive_count: int,
        cap: timedelta,
    ) -> None:
        record = scripted("message-1", RETRY, receive_count=receive_count)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", receive_count): backoff_within(cap)
        }

    def test_postpones_each_retried_record_by_the_backoff_for_its_own_receive_count(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-first", RETRY, receive_count=1),
            scripted("message-third", RETRY, receive_count=3),
        )

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-first", 1): backoff_within(FIRST_CAP),
            handle_of("message-third", 3): backoff_within(FIRST_CAP * 4),
        }

    def test_postpones_a_record_with_one_retried_event_among_registered_ones(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", REGISTERED, RETRY, REGISTERED)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1"): backoff_within(FIRST_CAP)
        }

    def test_postpones_a_record_whose_event_has_no_outcome_by_the_backoff(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", None, receive_count=2)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", 2): backoff_within(FIRST_CAP * 2)
        }

    def test_postpones_a_record_with_a_registered_event_and_one_without_outcome(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", REGISTERED, None)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1"): backoff_within(FIRST_CAP)
        }

    def test_postpones_a_record_with_a_retried_event_and_a_poisoned_one(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", POISONED, RETRY)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1"): backoff_within(FIRST_CAP)
        }

    def test_postpones_a_record_with_a_poisoned_event_and_one_without_outcome(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", POISONED, None)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1"): backoff_within(FIRST_CAP)
        }

    def test_postpones_only_the_records_that_failed(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-ok", REGISTERED),
            scripted("message-retry", RETRY),
            scripted("message-duplicate", IngestOutcome.DUPLICATE),
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-retry")]

    def test_backs_off_with_its_own_randomness_when_given_no_backoff(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", RETRY)
        runtime = scripted_runtime(memory, monkeypatch, [record])

        SqsBatchIngest(runtime).handle(sqs_event(record.record))

        [delay] = memory.visibility.postponements.values()
        assert FIRST_CAP / 2 <= delay <= FIRST_CAP


class TestPostponementOfBusyRecords:
    @pytest.mark.parametrize("receive_count", BUSY_RECEIVE_COUNTS)
    def test_postpones_a_busy_record_by_the_ingest_lease(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        receive_count: int,
    ) -> None:
        record = scripted("message-1", BUSY, receive_count=receive_count)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", receive_count): DEFAULT_LEASE
        }

    def test_waits_out_the_lease_the_runtime_reports(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(CrawlioRuntime, "ingest_lease", SHORT_LEASE)
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", BUSY))

        scenario.run()

        assert scenario.postponed() == {handle_of("message-1"): SHORT_LEASE}

    def test_postpones_a_record_with_a_busy_event_among_registered_ones(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", REGISTERED, BUSY)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {handle_of("message-1"): DEFAULT_LEASE}

    def test_postpones_a_record_with_a_busy_event_and_a_poisoned_one_by_the_lease(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", POISONED, BUSY)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {handle_of("message-1"): DEFAULT_LEASE}

    @pytest.mark.parametrize(
        ("receive_count", "longer_wait"), RECEIVE_COUNTS_AGAINST_THE_LEASE
    )
    @pytest.mark.parametrize(
        "answers",
        [
            pytest.param((RETRY, BUSY), id="retry-then-busy"),
            pytest.param((BUSY, RETRY), id="busy-then-retry"),
        ],
    )
    def test_postpones_a_record_that_is_both_retried_and_busy_by_the_longer_wait(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        answers: tuple[IngestOutcome, ...],
        receive_count: int,
        longer_wait: timedelta,
    ) -> None:
        record = scripted("message-1", *answers, receive_count=receive_count)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", receive_count): longer_wait
        }

    def test_postpones_a_busy_event_and_one_without_outcome_by_the_longer_wait(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = scripted("message-1", BUSY, None, receive_count=TENTH_RECEIPT)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", TENTH_RECEIPT): backoff_within(LONGEST_CAP)
        }

    def test_waits_out_the_lease_of_one_record_without_delaying_another(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-busy", BUSY),
            scripted("message-retry", RETRY),
        )

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-busy"): DEFAULT_LEASE,
            handle_of("message-retry"): backoff_within(FIRST_CAP),
        }


class TestPostponementOfPoisonedRecords:
    @pytest.mark.parametrize(
        "answers",
        [
            pytest.param((POISONED,), id="one-poisoned-event"),
            pytest.param((POISONED, POISONED), id="two-poisoned-events"),
            pytest.param((REGISTERED, POISONED), id="poisoned-among-registered"),
        ],
    )
    def test_leaves_a_poisoned_record_to_the_visibility_timeout_of_its_queue(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        answers: tuple[IngestOutcome, ...],
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", *answers))

        scenario.run()

        assert scenario.postponed() == {}

    def test_still_reports_a_poisoned_record_as_failed(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", POISONED))

        response = scenario.run()

        assert failed_ids(response) == ["message-1"]

    def test_postpones_the_other_records_of_a_batch_with_a_poisoned_one(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-poisoned", POISONED),
            scripted("message-retry", RETRY),
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-retry")]


class TestNoPostponement:
    @pytest.mark.parametrize("outcome", TERMINAL_OUTCOMES)
    def test_never_postpones_an_acknowledged_record(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        outcome: IngestOutcome,
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", outcome))

        scenario.run()

        assert scenario.postponed() == {}

    @pytest.mark.parametrize("outcome", OUTCOMES_THAT_LEAVE_THE_QUEUE_TO_REDELIVER)
    def test_postpones_nothing_for_an_outcome_that_is_not_a_retry_or_busy(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        outcome: IngestOutcome,
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", outcome))

        scenario.run()

        assert scenario.postponed() == {}

    @pytest.mark.parametrize("record", UNREADABLE_RECORDS)
    def test_does_not_postpone_a_record_whose_body_cannot_be_decoded(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        record: dict[str, object],
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, unscripted(record))

        response = scenario.run()

        assert scenario.postponed() == {}
        assert failed_ids(response) == ["message-1"]

    def test_does_not_postpone_a_record_the_decoder_crashed_on(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        crashing = scripted("message-crash", REGISTERED)
        scenario = IngestScenario(
            memory,
            monkeypatch,
            crashing,
            decoder=CrashingDecoder("message-crash"),
        )

        response = scenario.run()

        assert scenario.postponed() == {}
        assert failed_ids(response) == ["message-crash"]

    def test_postpones_the_retried_records_next_to_an_undecodable_one(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            unscripted(sqs_record("message-bad", NOT_JSON)),
            scripted("message-retry", RETRY),
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-retry")]

    def test_does_not_postpone_an_s3_test_event(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = sqs_record("message-test", s3_test_event_notification())
        scenario = IngestScenario(memory, monkeypatch, unscripted(record))

        response = scenario.run()

        assert scenario.postponed() == {}
        assert failed_ids(response) == []

    def test_does_not_postpone_when_the_event_has_no_records(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch)

        response = scenario.run()

        assert scenario.postponed() == {}
        assert failed_ids(response) == []


class TestPostponementAfterABatchFailure:
    def test_postpones_every_decodable_record_by_the_backoff_for_its_receive_count(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", REGISTERED, receive_count=1),
            scripted("message-2", REGISTERED, receive_count=2),
            error=RuntimeError("batch failed"),
        )

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", 1): backoff_within(FIRST_CAP),
            handle_of("message-2", 2): backoff_within(FIRST_CAP * 2),
        }

    def test_postpones_a_record_that_would_have_been_busy_by_the_backoff(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", BUSY),
            error=RuntimeError("batch failed"),
        )

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1"): backoff_within(FIRST_CAP)
        }

    def test_does_not_postpone_an_undecodable_record_alongside_the_others(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", REGISTERED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
            error=RuntimeError("batch failed"),
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-1")]

    def test_still_reports_every_record_as_failed(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", REGISTERED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
            scripted("message-2", REGISTERED),
            error=RuntimeError("batch failed"),
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-1", "message-bad", "message-2"]


class TestPostponementPerQueue:
    def test_makes_one_postpone_call_for_each_queue_with_the_delays_of_its_records(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queues = RecordingQueues(memory.visibility)
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", BUSY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a2", RETRY, receive_count=2, queue_arn=INGEST_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert len(queues.calls) == 2
        assert queues.calls_by_queue() == {
            INGEST_QUEUE_ARN: {
                handle_of("message-a1"): backoff_within(FIRST_CAP),
                handle_of("message-a2", 2): backoff_within(FIRST_CAP * 2),
            },
            AUDIT_QUEUE_ARN: {handle_of("message-b1"): DEFAULT_LEASE},
        }

    def test_postpones_the_records_of_every_queue_in_the_memory_ports(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b", RETRY, queue_arn=AUDIT_QUEUE_ARN),
        )

        scenario.run()

        assert set(scenario.postponed()) == {
            handle_of("message-a"),
            handle_of("message-b"),
        }

    def test_makes_one_call_for_a_queue_whose_records_are_interleaved_with_another(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queues = RecordingQueues(memory.visibility)
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a2", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b2", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert sorted(call.queue_arn for call in queues.calls) == sorted(
            [INGEST_QUEUE_ARN, AUDIT_QUEUE_ARN]
        )

    def test_makes_no_postpone_call_for_a_queue_whose_records_all_succeeded(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queues = RecordingQueues(memory.visibility)
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b", REGISTERED, queue_arn=AUDIT_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert list(queues.calls_by_queue()) == [INGEST_QUEUE_ARN]

    def test_makes_no_postpone_call_when_nothing_needs_postponing(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queues = RecordingQueues(memory.visibility)
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-ok", REGISTERED),
            scripted("message-poisoned", POISONED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
            queues=queues,
        )

        scenario.run()

        assert queues.calls == []

    def test_makes_a_fresh_postpone_call_for_each_invocation(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queues = RecordingQueues(memory.visibility)
        scenario = IngestScenario(
            memory, monkeypatch, scripted("message-1", RETRY), queues=queues
        )

        scenario.run()
        scenario.run()

        assert len(queues.calls) == 2


class TestPostponementThatCannotBeCarriedOut:
    def test_warns_about_the_records_whose_handles_the_queue_refused(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        memory.visibility.refuse(handle_of("message-refused"))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-refused", RETRY),
            scripted("message-accepted", RETRY),
        )

        scenario.run()

        assert ingest_log.warnings_naming("message-refused") != []
        assert ingest_log.warnings_naming("message-accepted") == []

    def test_logs_the_warning_about_refused_handles_at_warning_level(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        memory.visibility.refuse(handle_of("message-1"))
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", RETRY))

        scenario.run()

        [warning] = ingest_log.warnings_naming("message-1")
        assert warning.levelno == logging.WARNING

    def test_postpones_the_records_whose_handles_the_queue_accepted(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory.visibility.refuse(handle_of("message-refused"))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-refused", RETRY),
            scripted("message-accepted", RETRY),
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-accepted")]

    def test_keeps_a_record_with_a_refused_handle_as_a_batch_item_failure(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory.visibility.refuse(handle_of("message-refused"))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-refused", RETRY),
            scripted("message-accepted", RETRY),
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-refused", "message-accepted"]

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_warns_about_every_record_of_a_queue_whose_postpone_call_raised(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unpostponable={INGEST_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-a2", BUSY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert ingest_log.warnings_naming("message-a1") != []
        assert ingest_log.warnings_naming("message-a2") != []
        assert ingest_log.warnings_naming("message-b") == []

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_still_postpones_the_other_queues_when_one_postpone_call_raised(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unpostponable={INGEST_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-b")]

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_keeps_the_records_as_batch_item_failures_when_a_postpone_call_raised(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unpostponable={INGEST_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-ok", REGISTERED, queue_arn=INGEST_QUEUE_ARN),
            queues=queues,
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-a"]

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_warns_about_every_record_of_a_queue_that_cannot_be_resolved(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unresolvable={AUDIT_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-b2", BUSY, queue_arn=AUDIT_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert ingest_log.warnings_naming("message-b1") != []
        assert ingest_log.warnings_naming("message-b2") != []
        assert ingest_log.warnings_naming("message-a") == []

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_still_postpones_the_other_queues_when_one_cannot_be_resolved(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unresolvable={AUDIT_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-b", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a", RETRY, queue_arn=INGEST_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        assert list(scenario.postponed()) == [handle_of("message-a")]

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_keeps_the_records_as_batch_item_failures_when_a_queue_cannot_be_resolved(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unresolvable={INGEST_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", RETRY),
            scripted("message-2", BUSY),
            queues=queues,
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-1", "message-2"]

    @pytest.mark.parametrize("changes", UNUSABLE_DELIVERIES)
    def test_warns_about_a_failed_record_whose_delivery_details_are_unusable(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        changes: Mapping[str, object],
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY).altered(changes),
            scripted("message-ok", RETRY),
        )

        scenario.run()

        assert ingest_log.warnings_naming("message-bad") != []
        assert ingest_log.warnings_naming("message-ok") == []

    @pytest.mark.parametrize("changes", UNUSABLE_DELIVERIES)
    def test_postpones_the_other_records_when_one_record_has_unusable_details(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        changes: Mapping[str, object],
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY).altered(changes),
            scripted("message-ok", RETRY, receive_count=2),
        )

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-ok", 2): backoff_within(FIRST_CAP * 2)
        }

    @pytest.mark.parametrize("changes", UNUSABLE_DELIVERIES)
    def test_keeps_a_record_with_unusable_details_as_a_batch_item_failure(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        changes: Mapping[str, object],
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY).altered(changes),
            scripted("message-ok", RETRY),
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-bad", "message-ok"]

    @pytest.mark.parametrize("changes", UNUSABLE_DELIVERIES)
    def test_does_not_warn_about_an_acknowledged_record_with_unusable_details(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        changes: Mapping[str, object],
    ) -> None:
        scenario = IngestScenario(
            memory, monkeypatch, scripted("message-1", REGISTERED).altered(changes)
        )

        response = scenario.run()

        assert ingest_log.warnings() == []
        assert failed_ids(response) == []

    def test_does_not_warn_when_every_failed_record_was_postponed(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-retry", RETRY),
            scripted("message-busy", BUSY),
            scripted("message-poisoned", POISONED),
        )

        scenario.run()

        assert ingest_log.warnings() == []


class TestPostponementSummary:
    def test_counts_the_postponed_and_the_poisoned_records(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-retry", RETRY),
            scripted("message-busy", BUSY),
            scripted("message-poisoned", POISONED),
            scripted("message-ok", REGISTERED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
        )

        scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "postponed") == 2
        assert extra_of(summary, "poisoned") == 1
        assert extra_of(summary, "failures") == 4

    def test_counts_nothing_when_every_record_was_acknowledged(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory, monkeypatch, scripted("message-1", REGISTERED)
        )

        scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "postponed") == 0
        assert extra_of(summary, "poisoned") == 0

    def test_counts_nothing_when_no_record_decodes(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        record = unscripted(sqs_record("message-bad", NOT_JSON))
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "postponed") == 0
        assert extra_of(summary, "poisoned") == 0

    def test_counts_only_the_records_whose_handles_the_queue_accepted(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        memory.visibility.refuse(handle_of("message-refused"))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-refused", RETRY),
            scripted("message-accepted", RETRY),
        )

        scenario.run()

        assert extra_of(ingest_log.summary(), "postponed") == 1

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_counts_no_postponed_record_when_the_postpone_call_raised(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unpostponable={INGEST_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory, monkeypatch, scripted("message-1", RETRY), queues=queues
        )

        scenario.run()

        assert extra_of(ingest_log.summary(), "postponed") == 0

    @pytest.mark.parametrize("failure", FAILURES_OF_A_QUEUE)
    def test_counts_no_postponed_record_when_the_queue_cannot_be_resolved(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        failure: Exception,
    ) -> None:
        queues = FaultyQueues(
            memory.visibility, unresolvable={INGEST_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory, monkeypatch, scripted("message-1", RETRY), queues=queues
        )

        scenario.run()

        assert extra_of(ingest_log.summary(), "postponed") == 0

    def test_counts_a_record_with_unusable_details_as_not_postponed(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY).altered({"receiptHandle": None}),
            scripted("message-ok", RETRY),
        )

        scenario.run()

        assert extra_of(ingest_log.summary(), "postponed") == 1

    @pytest.mark.parametrize(
        "answers",
        [
            pytest.param((POISONED, RETRY), id="poisoned-and-retried"),
            pytest.param((POISONED, BUSY), id="poisoned-and-busy"),
            pytest.param((POISONED, None), id="poisoned-and-without-outcome"),
        ],
    )
    def test_does_not_count_a_record_that_failed_for_more_than_poison(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        answers: tuple[IngestOutcome | None, ...],
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", *answers))

        scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "poisoned") == 0
        assert extra_of(summary, "postponed") == 1

    @pytest.mark.parametrize(
        "answers",
        [
            pytest.param((POISONED, POISONED), id="two-poisoned-events"),
            pytest.param((POISONED, REGISTERED), id="poisoned-among-registered"),
        ],
    )
    def test_counts_a_record_with_poisoned_events_once(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        answers: tuple[IngestOutcome, ...],
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", *answers))

        scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "poisoned") == 1
        assert extra_of(summary, "postponed") == 0

    def test_counts_the_postponed_records_after_a_batch_failure(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", POISONED),
            scripted("message-2", REGISTERED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
            error=RuntimeError("batch failed"),
        )

        scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "postponed") == 2
        assert extra_of(summary, "poisoned") == 0


class TestResponseUnchangedByPostponement:
    @pytest.mark.parametrize("outcome", EVERY_OUTCOME)
    def test_reports_a_record_exactly_when_its_outcome_is_not_terminal(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        outcome: IngestOutcome,
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", outcome))

        response = scenario.run()

        is_failure = outcome.disposition is not Disposition.TERMINAL
        assert failed_ids(response) == (["message-1"] if is_failure else [])

    def test_reports_the_failed_records_in_record_order(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-busy", BUSY),
            scripted("message-ok", REGISTERED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
            scripted("message-poisoned", POISONED),
            scripted("message-retry", RETRY),
            scripted("message-lost", None),
        )

        response = scenario.run()

        assert failed_ids(response) == [
            "message-busy",
            "message-bad",
            "message-poisoned",
            "message-retry",
            "message-lost",
        ]

    def test_answers_with_the_batch_item_failures_key(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", RETRY))

        response = scenario.run()

        assert response == {"batchItemFailures": [{"itemIdentifier": "message-1"}]}

    def test_reports_the_same_records_when_every_handle_is_refused(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory.visibility.refuse(handle_of("message-1"), handle_of("message-2"))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", RETRY),
            scripted("message-2", BUSY),
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-1", "message-2"]


class TestRuntimeQueues:
    def test_shares_the_ingest_service_lease_with_the_handler(
        self, memory: InMemoryPorts
    ) -> None:
        runtime = memory.runtime(bootstrapping_config())

        assert runtime.ingest_lease == DEFAULT_LEASE

    @pytest.mark.parametrize(
        "queue_arn", [INGEST_QUEUE_ARN, AUDIT_QUEUE_ARN, REPLAY_QUEUE_ARN]
    )
    def test_hands_out_the_visibility_of_the_memory_ports_for_every_queue(
        self, memory: InMemoryPorts, queue_arn: str
    ) -> None:
        runtime = memory.runtime(bootstrapping_config())

        runtime.queues.visibility_for(queue_arn).postpone(
            {handle_of("message-1"): FIVE_MINUTES}
        )

        assert dict(memory.visibility.postponements) == {
            handle_of("message-1"): FIVE_MINUTES
        }


class TestPostponementOfUnusualReceiveCounts:
    @pytest.mark.parametrize("receive_count", HUGE_RECEIVE_COUNTS)
    def test_caps_a_huge_receive_count_at_the_longest_backoff(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch, receive_count: int
    ) -> None:
        record = scripted("message-1", RETRY, receive_count=receive_count)
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", receive_count): backoff_within(LONGEST_CAP)
        }

    @pytest.mark.parametrize("spelling", SPELLED_THREES)
    def test_reads_a_receive_count_spelled_with_spaces_or_a_sign_as_the_number(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch, spelling: str
    ) -> None:
        record = scripted("message-1", RETRY).altered(count_attribute(spelling))
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        assert scenario.postponed() == {
            handle_of("message-1", 3): backoff_within(FIRST_CAP * 4)
        }

    @pytest.mark.parametrize("changes", ODD_UNUSABLE_DELIVERIES)
    def test_skips_a_record_with_an_odd_receipt_handle_or_receive_count(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        changes: dict[str, object],
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY).altered(changes),
            scripted("message-ok", RETRY),
        )

        response = scenario.run()

        assert set(scenario.postponed()) == {handle_of("message-ok")}
        assert failed_ids(response) == ["message-bad", "message-ok"]
        assert len(ingest_log.warnings_naming("message-bad")) == 1
        assert ingest_log.warnings_naming("message-ok") == []


class TestPostponementOfRecordsSharingDetails:
    def test_postpones_two_records_sharing_a_receipt_handle_in_one_entry(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = handle_by_object(
            memory,
            monkeypatch,
            {FIRST_OBJECT: RETRY, SECOND_OBJECT: RETRY},
            object_record("message-1", FIRST_OBJECT, SHARED_RECEIPT_HANDLE),
            object_record("message-2", SECOND_OBJECT, SHARED_RECEIPT_HANDLE),
        )

        assert dict(memory.visibility.postponements) == {
            MessageHandle(SHARED_RECEIPT_HANDLE, FIRST_RECEIPT): backoff_within(
                FIRST_CAP
            )
        }
        assert failed_ids(response) == ["message-1", "message-2"]
        assert memory.queues.queue_arns_asked == [INGEST_QUEUE_ARN]

    def test_warns_about_both_records_when_their_shared_receipt_handle_is_refused(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        memory.visibility.refuse(MessageHandle(SHARED_RECEIPT_HANDLE, FIRST_RECEIPT))

        handle_by_object(
            memory,
            monkeypatch,
            {FIRST_OBJECT: RETRY, SECOND_OBJECT: RETRY},
            object_record("message-1", FIRST_OBJECT, SHARED_RECEIPT_HANDLE),
            object_record("message-2", SECOND_OBJECT, SHARED_RECEIPT_HANDLE),
        )

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "message_ids") == ["message-1", "message-2"]
        assert extra_of(ingest_log.summary(), "postponed") == 0

    def test_reports_a_message_id_seen_twice_once_and_postpones_both_deliveries(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = handle_by_object(
            memory,
            monkeypatch,
            {FIRST_OBJECT: RETRY, SECOND_OBJECT: RETRY},
            object_record("message-dup", FIRST_OBJECT, "handle-first"),
            object_record("message-dup", SECOND_OBJECT, "handle-second"),
        )

        assert failed_ids(response) == ["message-dup"]
        assert set(memory.visibility.postponements) == {
            MessageHandle("handle-first", FIRST_RECEIPT),
            MessageHandle("handle-second", FIRST_RECEIPT),
        }

    def test_postpones_only_the_delivery_that_failed_when_its_duplicate_succeeded(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = handle_by_object(
            memory,
            monkeypatch,
            {FIRST_OBJECT: RETRY, SECOND_OBJECT: REGISTERED},
            object_record("message-dup", FIRST_OBJECT, "handle-first"),
            object_record("message-dup", SECOND_OBJECT, "handle-second"),
        )

        assert failed_ids(response) == ["message-dup"]
        assert dict(memory.visibility.postponements) == {
            MessageHandle("handle-first", FIRST_RECEIPT): backoff_within(FIRST_CAP)
        }


class TestPostponementBounds:
    @pytest.mark.parametrize("receive_count", RECEIVE_COUNTS_ACROSS_THE_CAP)
    @pytest.mark.parametrize(
        "answers",
        [
            pytest.param((RETRY,), id="retried"),
            pytest.param((BUSY,), id="busy"),
            pytest.param((RETRY, BUSY), id="retried-and-busy"),
            pytest.param((None,), id="without-outcome"),
        ],
    )
    def test_asks_for_a_delay_the_queue_can_apply(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        answers: tuple[IngestOutcome | None, ...],
        receive_count: int,
    ) -> None:
        queues = RecordingQueues(memory.visibility)
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", *answers, receive_count=receive_count),
            queues=queues,
        )

        scenario.run()

        [call] = queues.calls
        [delay] = call.delays.values()
        assert NO_DELAY < delay <= MAXIMUM_POSTPONEMENT

    def test_bounds_the_wait_of_a_busy_record_to_the_maximum_postponement(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(CrawlioRuntime, "ingest_lease", timedelta(hours=24))
        scenario = IngestScenario(memory, monkeypatch, scripted("message-1", BUSY))

        scenario.run()

        assert scenario.postponed() == {handle_of("message-1"): MAXIMUM_POSTPONEMENT}


class TestPostponementOfAnS3TestEvent:
    def test_acknowledges_the_test_event_next_to_a_retried_record(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        test_event = sqs_record("message-test", s3_test_event_notification())
        scenario = IngestScenario(
            memory,
            monkeypatch,
            unscripted(test_event),
            scripted("message-retry", RETRY),
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-retry"]
        assert set(scenario.postponed()) == {handle_of("message-retry")}

    def test_reports_but_does_not_postpone_the_test_event_after_a_batch_failure(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        test_event = sqs_record("message-test", s3_test_event_notification())
        scenario = IngestScenario(
            memory,
            monkeypatch,
            unscripted(test_event),
            scripted("message-retry", RETRY),
            error=RuntimeError("batch failed"),
        )

        response = scenario.run()

        assert failed_ids(response) == ["message-test", "message-retry"]
        assert set(scenario.postponed()) == {handle_of("message-retry")}
        assert ingest_log.warnings_naming("message-test") == []


class TestQueueResolution:
    def test_resolves_no_queue_when_nothing_needs_postponing(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-ok", REGISTERED),
            scripted("message-poisoned", POISONED),
            unscripted(sqs_record("message-bad", NOT_JSON)),
        )

        scenario.run()

        assert memory.queues.queue_arns_asked == []

    def test_resolves_each_queue_once_in_the_order_its_first_record_arrived(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a2", BUSY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b2", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-c1", RETRY, queue_arn=REPLAY_QUEUE_ARN),
        )

        scenario.run()

        assert memory.queues.queue_arns_asked == [
            INGEST_QUEUE_ARN,
            AUDIT_QUEUE_ARN,
            REPLAY_QUEUE_ARN,
        ]

    def test_resolves_each_queue_once_after_a_batch_failure(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a2", RETRY, queue_arn=INGEST_QUEUE_ARN),
            error=RuntimeError("batch failed"),
        )

        scenario.run()

        assert memory.queues.queue_arns_asked == [INGEST_QUEUE_ARN, AUDIT_QUEUE_ARN]


class TestPostponementThatPartlySucceeds:
    def test_warns_only_about_the_queue_that_refused_a_handle(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        memory.visibility.refuse(handle_of("message-a2"))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a2", RETRY, queue_arn=INGEST_QUEUE_ARN),
        )

        scenario.run()

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "queue_arn") == INGEST_QUEUE_ARN
        assert extra_of(warning, "message_ids") == ["message-a2"]
        assert extra_of(ingest_log.summary(), "postponed") == 2
        assert set(scenario.postponed()) == {
            handle_of("message-a1"),
            handle_of("message-b1"),
        }

    def test_postpones_the_other_queue_when_a_postpone_call_raised(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        failure = RuntimeError("postpone failed")
        queues = FaultyQueues(
            memory.visibility, unpostponable={AUDIT_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-b2", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "queue_arn") == AUDIT_QUEUE_ARN
        assert extra_of(warning, "message_ids") == ["message-b1", "message-b2"]
        assert extra_of(warning, "error") == "postpone failed"
        assert extra_of(ingest_log.summary(), "postponed") == 1
        assert set(scenario.postponed()) == {handle_of("message-a1")}

    def test_postpones_the_other_queue_when_a_queue_cannot_be_resolved(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        failure = TransientError("sqs.GetQueueUrl", "RequestThrottled")
        queues = FaultyQueues(
            memory.visibility, unresolvable={AUDIT_QUEUE_ARN: failure}
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-b1", RETRY, queue_arn=AUDIT_QUEUE_ARN),
            scripted("message-a1", RETRY, queue_arn=INGEST_QUEUE_ARN),
            queues=queues,
        )

        scenario.run()

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "queue_arn") == AUDIT_QUEUE_ARN
        assert extra_of(warning, "message_ids") == ["message-b1"]
        assert extra_of(warning, "error") == str(failure)
        assert set(scenario.postponed()) == {handle_of("message-a1")}


class TestPostponementSummaryEdges:
    def test_counts_nothing_when_every_record_is_undecodable(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            unscripted(sqs_record("message-1", NOT_JSON)),
            unscripted(sqs_record_without_body("message-2")),
            unscripted(sqs_record_with_raw_body("message-3", 42)),
            unscripted(scripted("message-4", RETRY).record),
            decoder=CrashingDecoder("message-4"),
        )

        response = scenario.run()

        summary = ingest_log.summary()
        assert extra_of(summary, "records") == 4
        assert extra_of(summary, "events") == 0
        assert extra_of(summary, "failures") == 4
        assert extra_of(summary, "postponed") == 0
        assert extra_of(summary, "poisoned") == 0
        assert extra_of(summary, "outcomes") == {}
        assert failed_ids(response) == [f"message-{number}" for number in range(1, 5)]
        assert memory.queues.queue_arns_asked == []

    def test_postpones_a_busy_retried_and_poisoned_record_by_the_longer_backoff(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        record = scripted(
            "message-1", BUSY, RETRY, POISONED, receive_count=TENTH_RECEIPT
        )
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        summary = ingest_log.summary()
        assert scenario.postponed() == {
            handle_of("message-1", TENTH_RECEIPT): backoff_within(LONGEST_CAP)
        }
        assert extra_of(summary, "postponed") == 1
        assert extra_of(summary, "poisoned") == 0

    def test_counts_but_does_not_warn_about_a_poisoned_record_with_unusable_details(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        record = scripted("message-1", POISONED).altered({"receiptHandle": ABSENT})
        scenario = IngestScenario(memory, monkeypatch, record)

        scenario.run()

        summary = ingest_log.summary()
        assert ingest_log.warnings() == []
        assert extra_of(summary, "poisoned") == 1
        assert extra_of(summary, "postponed") == 0

    def test_warns_about_unusable_details_after_a_batch_failure(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY).altered({"receiptHandle": ABSENT}),
            scripted("message-ok", RETRY),
            error=RuntimeError("batch failed"),
        )

        scenario.run()

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "message_ids") == ["message-bad"]
        assert set(scenario.postponed()) == {handle_of("message-ok")}


class TestResponseBytes:
    def test_answers_the_failed_records_of_a_mixed_batch_in_record_order(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response_text = response_text_of(memory, monkeypatch, memory.queues)

        assert response_text == RESPONSE_OF_THE_MIXED_BATCH

    @pytest.mark.parametrize("break_postponement", POSTPONEMENT_BREAKERS)
    def test_answers_the_same_bytes_whatever_goes_wrong_with_the_postponement(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        break_postponement: Callable[[InMemoryPorts], QueueVisibilities],
    ) -> None:
        queues = break_postponement(memory)

        response_text = response_text_of(memory, monkeypatch, queues)

        assert response_text == RESPONSE_OF_THE_MIXED_BATCH


class TestPostponementThroughTheSqsClient:
    def test_postpones_each_record_on_the_queue_url_of_its_own_arn(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch, sqs: StubbedSqs
    ) -> None:
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(INGEST_QUEUE, postponement_of("message-a", FIRST_BACKOFF_SECONDS))
        sqs.resolves(AUDIT_QUEUE)
        sqs.confirms(AUDIT_QUEUE, postponement_of("message-b", LEASE_SECONDS))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-a", RETRY),
            scripted("message-b", BUSY, queue_arn=AUDIT_QUEUE_ARN),
            queues=sqs.queues,
        )

        scenario.run()

        sqs.stubber.assert_no_pending_responses()

    def test_looks_a_queue_up_once_over_two_batches(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch, sqs: StubbedSqs
    ) -> None:
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(INGEST_QUEUE, postponement_of("message-1", FIRST_BACKOFF_SECONDS))
        sqs.confirms(INGEST_QUEUE, postponement_of("message-2", FIRST_BACKOFF_SECONDS))
        first = IngestScenario(
            memory, monkeypatch, scripted("message-1", RETRY), queues=sqs.queues
        )
        second = IngestScenario(
            memory, monkeypatch, scripted("message-2", RETRY), queues=sqs.queues
        )

        first.run()
        second.run()

        sqs.stubber.assert_no_pending_responses()
        assert sqs.operation_names == [
            "GetQueueUrl",
            "ChangeMessageVisibilityBatch",
            "ChangeMessageVisibilityBatch",
        ]

    def test_looks_the_queue_up_again_in_the_next_batch_after_a_failed_lookup(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        sqs: StubbedSqs,
    ) -> None:
        sqs.cannot_resolve()
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(INGEST_QUEUE, postponement_of("message-2", FIRST_BACKOFF_SECONDS))
        first = IngestScenario(
            memory, monkeypatch, scripted("message-1", RETRY), queues=sqs.queues
        )
        second = IngestScenario(
            memory, monkeypatch, scripted("message-2", RETRY), queues=sqs.queues
        )

        first_response = first.run()
        second_response = second.run()

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "message_ids") == ["message-1"]
        assert failed_ids(first_response) == ["message-1"]
        assert failed_ids(second_response) == ["message-2"]
        sqs.stubber.assert_no_pending_responses()
        assert sqs.operation_names == [
            "GetQueueUrl",
            "GetQueueUrl",
            "ChangeMessageVisibilityBatch",
        ]

    @pytest.mark.parametrize("queue_arn", NOT_QUEUE_ARNS)
    def test_warns_about_a_record_whose_queue_arn_is_not_a_queue_and_postpones_the_rest(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        sqs: StubbedSqs,
        queue_arn: str,
    ) -> None:
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(INGEST_QUEUE, postponement_of("message-ok", FIRST_BACKOFF_SECONDS))
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-bad", RETRY, queue_arn=queue_arn),
            scripted("message-ok", RETRY),
            queues=sqs.queues,
        )

        response = scenario.run()

        [warning] = ingest_log.warnings_naming("message-bad")
        assert extra_of(warning, "queue_arn") == queue_arn
        assert ingest_log.warnings_naming("message-ok") == []
        assert failed_ids(response) == ["message-bad", "message-ok"]
        sqs.stubber.assert_no_pending_responses()
        assert sqs.operation_names == [
            "GetQueueUrl",
            "ChangeMessageVisibilityBatch",
        ]

    def test_warns_only_about_the_record_whose_entry_the_queue_refused(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        sqs: StubbedSqs,
    ) -> None:
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(
            INGEST_QUEUE,
            postponement_of("message-1", FIRST_BACKOFF_SECONDS),
            postponement_of("message-2", FIRST_BACKOFF_SECONDS),
            refusing=[1],
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", RETRY),
            scripted("message-2", RETRY),
            queues=sqs.queues,
        )

        response = scenario.run()

        [warning] = ingest_log.warnings()
        assert extra_of(warning, "message_ids") == ["message-2"]
        assert extra_of(ingest_log.summary(), "postponed") == 1
        assert failed_ids(response) == ["message-1", "message-2"]

    def test_postpones_eleven_records_in_two_requests_after_one_lookup(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        sqs: StubbedSqs,
    ) -> None:
        message_ids = [f"message-{number:02d}" for number in range(1, 12)]
        entries = [
            postponement_of(message_id, FIRST_BACKOFF_SECONDS)
            for message_id in message_ids
        ]
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(INGEST_QUEUE, *entries[:10])
        sqs.confirms(INGEST_QUEUE, *entries[10:])
        scenario = IngestScenario(
            memory,
            monkeypatch,
            *(scripted(message_id, RETRY) for message_id in message_ids),
            queues=sqs.queues,
        )

        scenario.run()

        sqs.stubber.assert_no_pending_responses()
        assert ingest_log.warnings() == []
        assert extra_of(ingest_log.summary(), "postponed") == 11

    def test_warns_about_the_first_ten_records_when_their_request_failed(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        sqs: StubbedSqs,
    ) -> None:
        message_ids = [f"message-{number:02d}" for number in range(1, 12)]
        entries = [
            postponement_of(message_id, FIRST_BACKOFF_SECONDS)
            for message_id in message_ids
        ]
        sqs.resolves(INGEST_QUEUE)
        sqs.fails_the_request(INGEST_QUEUE, *entries[:10])
        sqs.confirms(INGEST_QUEUE, *entries[10:])
        scenario = IngestScenario(
            memory,
            monkeypatch,
            *(scripted(message_id, RETRY) for message_id in message_ids),
            queues=sqs.queues,
        )

        response = scenario.run()

        [warning] = ingest_log.warnings()
        summary = ingest_log.summary()
        assert extra_of(warning, "message_ids") == message_ids[:10]
        assert extra_of(summary, "postponed") == 1
        assert extra_of(summary, "failures") == 11
        assert failed_ids(response) == message_ids

    def test_bounds_a_lease_longer_than_the_maximum_on_the_wire(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch, sqs: StubbedSqs
    ) -> None:
        monkeypatch.setattr(CrawlioRuntime, "ingest_lease", timedelta(hours=24))
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(INGEST_QUEUE, postponement_of("message-1", MAXIMUM_SECONDS))
        scenario = IngestScenario(
            memory, monkeypatch, scripted("message-1", BUSY), queues=sqs.queues
        )

        scenario.run()

        sqs.stubber.assert_no_pending_responses()

    def test_caps_a_huge_receive_count_at_the_longest_backoff_on_the_wire(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch, sqs: StubbedSqs
    ) -> None:
        sqs.resolves(INGEST_QUEUE)
        sqs.confirms(
            INGEST_QUEUE, postponement_of("message-1", LONGEST_BACKOFF_SECONDS)
        )
        scenario = IngestScenario(
            memory,
            monkeypatch,
            scripted("message-1", RETRY, receive_count=999_999),
            queues=sqs.queues,
        )

        scenario.run()

        sqs.stubber.assert_no_pending_responses()
