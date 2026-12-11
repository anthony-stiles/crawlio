import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

import pytest
from crawlio.adapters.aws.s3_notifications import S3NotificationDecoder
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.application.ingest import IngestService
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.state import ReceiptStatus
from crawlio.handlers.ingest import (
    BatchResponse,
    IngestEventError,
    SqsBatchIngest,
    handler,
)
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.event_sink import EventSink

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BUCKET,
    BUS_NAME,
    CRAWLIO_VERSION,
    INVENTORY_REF,
    FlakySink,
    UnreachableSink,
    bootstrapping_config,
    build_runtime,
    event_bus_sink,
    inventory_key,
    inventory_parquet,
    new_memory_ports,
    put_inventory_object,
    with_event_bus_sink,
)
from .sqs_fixtures import (
    created_notification,
    eventbridge_created_notification,
    eventbridge_removed_notification,
    eventbridge_restore_completed_notification,
    removed_notification,
    restore_completed_notification,
    s3_test_event_notification,
    sns_notification,
    sqs_event,
    sqs_record,
    sqs_record_with_raw_body,
    sqs_record_without_body,
)

INGEST_LOGGER = "crawlio.handlers.ingest"
UNDECODABLE_MESSAGE = "undecodable notification"
BATCH_FAILED_MESSAGE = "ingest batch failed"
BATCH_HANDLED_MESSAGE = "ingest batch handled"
LEASE = timedelta(minutes=5)
FIRST_INVOCATION_MILLISECONDS = 90_000
SECOND_INVOCATION_MILLISECONDS = 45_000
NOT_JSON = "{not json"
GOOD_ID = "message-good"
UNDECODABLE_ID = "message-undecodable"
TEST_EVENT_ID = "message-test-event"
RETRY_ID = "message-retry"
LAST_ID = "message-last"
INVOCATION_STARTED = "start_invocation"
DECODED = "decode"
BATCH_HANDLED = "handle_batch"

NotificationOf = Callable[[ObjectVersion], str]
RemovalNotificationOf = Callable[[ObjectKey], str]
Stager = Callable[[InMemoryPorts], ObjectVersion]
EventOf = Callable[[InMemoryPorts], Mapping[str, object]]


CONTEXT = FakeLambdaContext()


def sns_wrapped_created(version: ObjectVersion) -> str:
    return sns_notification(created_notification(version))


CREATED_SHAPES = [
    pytest.param(created_notification, id="direct"),
    pytest.param(sns_wrapped_created, id="sns-wrapped"),
    pytest.param(eventbridge_created_notification, id="eventbridge"),
]
REMOVED_SHAPES = [
    pytest.param(removed_notification, id="direct"),
    pytest.param(eventbridge_removed_notification, id="eventbridge"),
]
RESTORE_SHAPES = [
    pytest.param(restore_completed_notification, id="direct"),
    pytest.param(eventbridge_restore_completed_notification, id="eventbridge"),
]
TEST_EVENT_BODIES = [
    pytest.param(s3_test_event_notification(), id="direct"),
    pytest.param(sns_notification(s3_test_event_notification()), id="sns-wrapped"),
]
UNDECODABLE_BODIES = [
    pytest.param(NOT_JSON, id="not-json"),
    pytest.param("[]", id="json-array"),
    pytest.param('{"unexpected": true}', id="unsupported-document"),
]
UNREADABLE_RECORDS = [
    pytest.param(sqs_record("message-1", NOT_JSON), id="not-json"),
    pytest.param(sqs_record_without_body("message-1"), id="missing-body"),
    pytest.param(sqs_record_with_raw_body("message-1", 42), id="number-body"),
    pytest.param(sqs_record_with_raw_body("message-1", None), id="null-body"),
    pytest.param(
        sqs_record_with_raw_body("message-1", {"Records": []}), id="mapping-body"
    ),
]


class BatchSpy:
    def __init__(self, ingest: IngestService) -> None:
        self._delegate = ingest.handle_batch
        self._error: Exception | None = None
        self.batches: list[tuple[ObjectEvent, ...]] = []

    def fail_with(self, error: Exception) -> None:
        self._error = error

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        self.batches.append(tuple(events))
        if self._error is not None:
            raise self._error

        return self._delegate(events)


class RecordingDecoder(S3NotificationDecoder):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def decode(self, body: str, correlation_id: str) -> tuple[ObjectEvent, ...]:
        self.calls.append((body, correlation_id))

        return super().decode(body, correlation_id)


class ScriptedBatch:
    def __init__(self, outcomes: Sequence[IngestOutcome]) -> None:
        self._outcomes = tuple(outcomes)

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        return dict(zip(events, self._outcomes, strict=True))


class CallTrail:
    def __init__(self) -> None:
        self._entries: list[str] = []

    @property
    def entries(self) -> list[str]:
        return list(self._entries)

    def record(self, entry: str) -> None:
        self._entries.append(entry)


class TrailingInvocationStart:
    def __init__(self, runtime: CrawlioRuntime, trail: CallTrail) -> None:
        self._delegate = runtime.start_invocation
        self._trail = trail

    def __call__(self) -> None:
        self._trail.record(INVOCATION_STARTED)
        self._delegate()


class TrailingBatch:
    def __init__(self, ingest: IngestService, trail: CallTrail) -> None:
        self._delegate = ingest.handle_batch
        self._trail = trail

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        self._trail.record(BATCH_HANDLED)

        return self._delegate(events)


class TrailingDecoder(S3NotificationDecoder):
    def __init__(self, trail: CallTrail) -> None:
        self._trail = trail

    def decode(self, body: str, correlation_id: str) -> tuple[ObjectEvent, ...]:
        self._trail.record(DECODED)

        return super().decode(body, correlation_id)


@dataclass(frozen=True, slots=True)
class TrailedIngest:
    memory: InMemoryPorts
    ingest: SqsBatchIngest
    trail: CallTrail


@dataclass(frozen=True, slots=True)
class IngestHarness:
    memory: InMemoryPorts
    ingest: SqsBatchIngest
    batches: BatchSpy

    def handle(self, *records: Mapping[str, object]) -> BatchResponse:
        return self.ingest.handle(sqs_event(*records))

    def published_types(self) -> list[EventType]:
        return published_types(self.memory.log)


class IngestLog:
    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=INGEST_LOGGER)
        self._caplog = caplog

    def records(self, message: str) -> list[logging.LogRecord]:
        return [
            record
            for record in self._caplog.records
            if record.name == INGEST_LOGGER and record.getMessage() == message
        ]

    def single(self, message: str) -> logging.LogRecord:
        [record] = self.records(message)

        return record


def published_types(sink: RecordingSink | FlakySink) -> list[EventType]:
    return [envelope.type for envelope in sink.published]


def failed_ids(response: BatchResponse) -> list[str]:
    return [failure["itemIdentifier"] for failure in response["batchItemFailures"]]


def extra_of(record: logging.LogRecord, name: str) -> object:
    return vars(record)[name]


def hold_lease(memory: InMemoryPorts, version: ObjectVersion) -> None:
    memory.receipts.claim(version, LEASE)


def receipt_count(memory: InMemoryPorts) -> int:
    return sum(
        len(list(memory.receipts.receipts_for_table(INVENTORY_REF, status)))
        for status in ReceiptStatus
    )


def harness_over(
    memory: InMemoryPorts, runtime: CrawlioRuntime, monkeypatch: pytest.MonkeyPatch
) -> IngestHarness:
    spy = BatchSpy(runtime.ingest)
    monkeypatch.setattr(runtime.ingest, "handle_batch", spy)

    return IngestHarness(memory, SqsBatchIngest(runtime), spy)


def harness_with_bus(
    memory: InMemoryPorts, bus: EventSink, monkeypatch: pytest.MonkeyPatch
) -> IngestHarness:
    config = bootstrapping_config([event_bus_sink()])
    ports = with_event_bus_sink(memory.ports(), bus)
    runtime = CrawlioRuntime(config, ports, False, CRAWLIO_VERSION)

    return harness_over(memory, runtime, monkeypatch)


def mixed_batch(memory: InMemoryPorts) -> list[dict[str, object]]:
    good, retry, last = (
        put_inventory_object(memory, f"part-{number}.parquet") for number in range(3)
    )
    hold_lease(memory, retry)

    return [
        sqs_record(GOOD_ID, created_notification(good)),
        sqs_record(UNDECODABLE_ID, NOT_JSON),
        sqs_record(TEST_EVENT_ID, s3_test_event_notification()),
        sqs_record(RETRY_ID, created_notification(retry)),
        sqs_record(LAST_ID, created_notification(last)),
    ]


def stage_rejected_object(memory: InMemoryPorts) -> ObjectVersion:
    return put_inventory_object(memory, data=b"not a parquet file")


def stage_object_outside_tables(memory: InMemoryPorts) -> ObjectVersion:
    key = ObjectKey(BUCKET, "elsewhere/part-0.parquet")

    return memory.objects.put(key, inventory_parquet())


def created_record(
    memory: InMemoryPorts, message_id: str, *file_names: str
) -> dict[str, object]:
    versions = [put_inventory_object(memory, name) for name in file_names]

    return sqs_record(message_id, created_notification(*versions))


def ingest_answering(
    memory: InMemoryPorts,
    monkeypatch: pytest.MonkeyPatch,
    *outcomes: IngestOutcome,
) -> SqsBatchIngest:
    runtime = build_runtime(memory, bootstrapping_config())
    monkeypatch.setattr(runtime.ingest, "handle_batch", ScriptedBatch(outcomes))

    return SqsBatchIngest(runtime)


def expected_failures(outcome: IngestOutcome) -> list[str]:
    if outcome.disposition is Disposition.TERMINAL:
        return []

    return ["message-1"]


EVERY_OUTCOME = [pytest.param(outcome, id=outcome.value) for outcome in IngestOutcome]


def stage_misplaced_object(memory: InMemoryPorts) -> ObjectVersion:
    key = ObjectKey(BUCKET, "lake/inventory/part-0.parquet")

    return memory.objects.put(key, inventory_parquet())


def registrable_event(memory: InMemoryPorts) -> Mapping[str, object]:
    version = put_inventory_object(memory)

    return sqs_event(sqs_record("message-1", created_notification(version)))


def undecodable_event(_memory: InMemoryPorts) -> Mapping[str, object]:
    return sqs_event(sqs_record("message-1", NOT_JSON))


def bodiless_event(_memory: InMemoryPorts) -> Mapping[str, object]:
    return sqs_event(sqs_record_without_body("message-1"))


def s3_test_notification_event(_memory: InMemoryPorts) -> Mapping[str, object]:
    return sqs_event(sqs_record("message-1", s3_test_event_notification()))


def empty_event(_memory: InMemoryPorts) -> Mapping[str, object]:
    return sqs_event()


ANY_WELL_FORMED_EVENT = [
    pytest.param(registrable_event, id="registrable-record"),
    pytest.param(undecodable_event, id="every-record-undecodable"),
    pytest.param(bodiless_event, id="record-without-body"),
    pytest.param(s3_test_notification_event, id="s3-test-event"),
    pytest.param(empty_event, id="empty-batch"),
]
MALFORMED_EVENTS = [
    pytest.param({}, id="missing-records"),
    pytest.param({"Records": "message-1"}, id="records-is-text"),
    pytest.param({"Records": None}, id="records-is-null"),
    pytest.param({"Records": ["message-1"]}, id="record-is-not-a-mapping"),
    pytest.param({"Records": [{"body": NOT_JSON}]}, id="record-without-message-id"),
    pytest.param({"Records": [sqs_record("   ", NOT_JSON)]}, id="blank-message-id"),
]


@pytest.fixture
def memory() -> InMemoryPorts:
    return new_memory_ports()


@pytest.fixture
def harness(memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch) -> IngestHarness:
    runtime = build_runtime(memory, bootstrapping_config())

    return harness_over(memory, runtime, monkeypatch)


@pytest.fixture
def trail() -> CallTrail:
    return CallTrail()


@pytest.fixture
def trailed_ingest(
    memory: InMemoryPorts, trail: CallTrail, monkeypatch: pytest.MonkeyPatch
) -> TrailedIngest:
    runtime = build_runtime(memory, bootstrapping_config())
    start = TrailingInvocationStart(runtime, trail)
    monkeypatch.setattr(runtime, "start_invocation", start)
    batch = TrailingBatch(runtime.ingest, trail)
    monkeypatch.setattr(runtime.ingest, "handle_batch", batch)

    return TrailedIngest(memory, SqsBatchIngest(runtime, TrailingDecoder(trail)), trail)


@pytest.fixture
def ingest_log(caplog: pytest.LogCaptureFixture) -> IngestLog:
    return IngestLog(caplog)


@pytest.fixture
def installed_runtime(memory: InMemoryPorts) -> Iterator[CrawlioRuntime]:
    runtime = memory.runtime(bootstrapping_config())
    LAMBDA_RUNTIME.use(runtime)

    yield runtime

    LAMBDA_RUNTIME.reset()


class TestSqsBatchIngestRegistration:
    @pytest.mark.parametrize("notification_of", CREATED_SHAPES)
    def test_registers_the_object_of_a_created_notification(
        self, harness: IngestHarness, notification_of: NotificationOf
    ) -> None:
        version = put_inventory_object(harness.memory)

        response = harness.handle(sqs_record("message-1", notification_of(version)))

        assert failed_ids(response) == []
        assert harness.published_types() == BOOTSTRAP_EVENT_TYPES

    def test_answers_with_the_batch_item_failures_key(
        self, harness: IngestHarness
    ) -> None:
        version = put_inventory_object(harness.memory)

        response = harness.handle(
            sqs_record("message-1", created_notification(version))
        )

        assert response == {"batchItemFailures": []}

    def test_correlates_published_events_with_the_message_id(
        self, harness: IngestHarness
    ) -> None:
        version = put_inventory_object(harness.memory)

        harness.handle(sqs_record("message-7", created_notification(version)))

        correlation_ids = {e.correlation_id for e in harness.memory.log.published}
        assert correlation_ids == {"message-7"}

    @pytest.mark.parametrize("notification_of", RESTORE_SHAPES)
    def test_acknowledges_a_notification_without_object_events(
        self, harness: IngestHarness, notification_of: NotificationOf
    ) -> None:
        version = put_inventory_object(harness.memory)

        response = harness.handle(sqs_record("message-1", notification_of(version)))

        assert failed_ids(response) == []
        assert harness.memory.log.published == ()


class TestSqsBatchIngestTestEvents:
    @pytest.mark.parametrize("body", TEST_EVENT_BODIES)
    def test_acknowledges_an_s3_test_event(
        self, harness: IngestHarness, body: str
    ) -> None:
        response = harness.handle(sqs_record("message-1", body))

        assert failed_ids(response) == []

    @pytest.mark.parametrize("body", TEST_EVENT_BODIES)
    def test_leaves_no_trace_of_an_s3_test_event(
        self, harness: IngestHarness, body: str
    ) -> None:
        harness.handle(sqs_record("message-1", body))

        assert harness.memory.log.published == ()
        assert harness.memory.catalog.get_table(INVENTORY_REF) is None
        assert receipt_count(harness.memory) == 0

    @pytest.mark.parametrize("body", TEST_EVENT_BODIES)
    def test_does_not_ingest_a_batch_made_of_test_events(
        self, harness: IngestHarness, body: str
    ) -> None:
        harness.handle(sqs_record("message-1", body), sqs_record("message-2", body))

        assert harness.batches.batches == []


class TestSqsBatchIngestUndecodableRecords:
    @pytest.mark.parametrize("body", UNDECODABLE_BODIES)
    def test_reports_a_record_whose_body_is_not_a_supported_notification(
        self, harness: IngestHarness, body: str
    ) -> None:
        response = harness.handle(sqs_record("message-1", body))

        assert failed_ids(response) == ["message-1"]

    @pytest.mark.parametrize("record", UNREADABLE_RECORDS)
    def test_reports_a_record_whose_body_is_missing_or_unreadable(
        self, harness: IngestHarness, record: dict[str, object]
    ) -> None:
        response = harness.handle(record)

        assert failed_ids(response) == ["message-1"]

    @pytest.mark.parametrize("record", UNREADABLE_RECORDS)
    def test_logs_a_warning_naming_the_message_id(
        self,
        harness: IngestHarness,
        ingest_log: IngestLog,
        record: dict[str, object],
    ) -> None:
        harness.handle(record)

        warning = ingest_log.single(UNDECODABLE_MESSAGE)
        assert warning.levelno == logging.WARNING
        assert extra_of(warning, "message_id") == "message-1"

    def test_logs_the_decode_error_text(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        harness.handle(sqs_record("message-1", NOT_JSON))

        warning = ingest_log.single(UNDECODABLE_MESSAGE)
        assert "not valid JSON" in str(extra_of(warning, "error"))

    def test_logs_one_warning_per_undecodable_record(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        harness.handle(
            sqs_record("message-1", NOT_JSON),
            sqs_record("message-2", NOT_JSON),
            sqs_record_without_body("message-3"),
        )

        warnings = ingest_log.records(UNDECODABLE_MESSAGE)
        assert [extra_of(warning, "message_id") for warning in warnings] == [
            "message-1",
            "message-2",
            "message-3",
        ]

    def test_does_not_ingest_when_no_record_decodes(
        self, harness: IngestHarness
    ) -> None:
        harness.handle(sqs_record("message-1", NOT_JSON))

        assert harness.batches.batches == []


class TestSqsBatchIngestDecoding:
    def test_decodes_each_body_with_its_message_id_as_correlation_id(
        self, memory: InMemoryPorts
    ) -> None:
        decoder = RecordingDecoder()
        ingest = SqsBatchIngest(build_runtime(memory, bootstrapping_config()), decoder)
        first = created_notification(put_inventory_object(memory, "part-0.parquet"))

        ingest.handle(
            sqs_event(sqs_record("message-1", first), sqs_record("message-2", NOT_JSON))
        )

        assert decoder.calls == [(first, "message-1"), (NOT_JSON, "message-2")]

    def test_reports_a_record_the_given_decoder_rejects(
        self, memory: InMemoryPorts
    ) -> None:
        decoder = RecordingDecoder()
        ingest = SqsBatchIngest(build_runtime(memory, bootstrapping_config()), decoder)

        response = ingest.handle(sqs_event(sqs_record("message-1", NOT_JSON)))

        assert failed_ids(response) == ["message-1"]


class TestSqsBatchIngestMixedBatches:
    def test_reports_exactly_the_undecodable_and_retry_records_in_order(
        self, harness: IngestHarness
    ) -> None:
        records = mixed_batch(harness.memory)

        response = harness.handle(*records)

        assert failed_ids(response) == [UNDECODABLE_ID, RETRY_ID]

    def test_registers_the_objects_of_the_acknowledged_records(
        self, harness: IngestHarness
    ) -> None:
        records = mixed_batch(harness.memory)

        harness.handle(*records)

        assert harness.published_types() == BOOTSTRAP_EVENT_TYPES

    def test_hands_every_decoded_event_to_one_batch_in_record_order(
        self, harness: IngestHarness
    ) -> None:
        records = mixed_batch(harness.memory)

        harness.handle(*records)

        [batch] = harness.batches.batches
        assert [(e.kind, e.key, e.correlation_id) for e in batch] == [
            (ObjectEventKind.CREATED, inventory_key("part-0.parquet"), GOOD_ID),
            (ObjectEventKind.CREATED, inventory_key("part-1.parquet"), RETRY_ID),
            (ObjectEventKind.CREATED, inventory_key("part-2.parquet"), LAST_ID),
        ]

    def test_keeps_the_events_of_a_record_with_several_objects_together(
        self, harness: IngestHarness
    ) -> None:
        first = put_inventory_object(harness.memory, "part-0.parquet")
        second = put_inventory_object(harness.memory, "part-1.parquet")

        harness.handle(sqs_record("message-1", created_notification(first, second)))

        [batch] = harness.batches.batches
        assert [(e.key, e.correlation_id) for e in batch] == [
            (first.key, "message-1"),
            (second.key, "message-1"),
        ]


class TestSqsBatchIngestDuplicates:
    def test_acknowledges_two_records_carrying_the_same_object(
        self, harness: IngestHarness
    ) -> None:
        version = put_inventory_object(harness.memory)
        body = created_notification(version)

        response = harness.handle(
            sqs_record("message-1", body), sqs_record("message-2", body)
        )

        assert failed_ids(response) == []

    def test_publishes_the_shared_object_once(self, harness: IngestHarness) -> None:
        version = put_inventory_object(harness.memory)
        body = created_notification(version)

        harness.handle(sqs_record("message-1", body), sqs_record("message-2", body))

        assert harness.published_types() == BOOTSTRAP_EVENT_TYPES

    def test_acknowledges_a_redelivered_record_of_a_registered_object(
        self, harness: IngestHarness
    ) -> None:
        version = put_inventory_object(harness.memory)
        record = sqs_record("message-1", created_notification(version))
        harness.handle(record)

        response = harness.handle(record)

        assert failed_ids(response) == []
        assert harness.published_types() == BOOTSTRAP_EVENT_TYPES

    def test_reports_a_repeated_message_id_once(self, harness: IngestHarness) -> None:
        record = sqs_record("message-1", NOT_JSON)

        response = harness.handle(record, record)

        assert failed_ids(response) == ["message-1"]

    def test_reports_each_failing_message_id_once_in_record_order(
        self, harness: IngestHarness
    ) -> None:
        second = sqs_record("message-2", NOT_JSON)
        first = sqs_record("message-1", NOT_JSON)

        response = harness.handle(second, first, second)

        assert failed_ids(response) == ["message-2", "message-1"]


class TestSqsBatchIngestRetries:
    def test_reports_a_record_when_one_of_its_objects_must_be_retried(
        self, harness: IngestHarness
    ) -> None:
        registered = put_inventory_object(harness.memory, "part-0.parquet")
        busy = put_inventory_object(harness.memory, "part-1.parquet")
        hold_lease(harness.memory, busy)

        response = harness.handle(
            sqs_record("message-1", created_notification(registered, busy))
        )

        assert failed_ids(response) == ["message-1"]

    def test_still_registers_the_other_objects_of_a_reported_record(
        self, harness: IngestHarness
    ) -> None:
        registered = put_inventory_object(harness.memory, "part-0.parquet")
        busy = put_inventory_object(harness.memory, "part-1.parquet")
        hold_lease(harness.memory, busy)

        harness.handle(sqs_record("message-1", created_notification(registered, busy)))

        assert harness.published_types() == BOOTSTRAP_EVENT_TYPES

    def test_reports_every_record_when_the_sink_is_unreachable(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus = UnreachableSink(f"eventbridge:{BUS_NAME}", "bus unreachable")
        harness = harness_with_bus(memory, bus, monkeypatch)
        first = put_inventory_object(memory, "part-0.parquet")
        second = put_inventory_object(memory, "part-1.parquet")

        response = harness.handle(
            sqs_record("message-1", created_notification(first)),
            sqs_record("message-2", created_notification(second)),
        )

        assert failed_ids(response) == ["message-1", "message-2"]

    def test_acknowledges_the_redelivered_record_once_the_sink_recovers(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus = FlakySink(f"eventbridge:{BUS_NAME}", failures=1)
        harness = harness_with_bus(memory, bus, monkeypatch)
        version = put_inventory_object(memory)
        record = sqs_record("message-1", created_notification(version))
        first_attempt = harness.handle(record)

        second_attempt = harness.handle(record)

        assert failed_ids(first_attempt) == ["message-1"]
        assert failed_ids(second_attempt) == []
        assert published_types(bus) == BOOTSTRAP_EVENT_TYPES


class TestSqsBatchIngestAcknowledgedOutcomes:
    @pytest.mark.parametrize(
        ("outcome", "stage"),
        [
            pytest.param(IngestOutcome.REJECTED, stage_rejected_object, id="rejected"),
            pytest.param(
                IngestOutcome.IGNORED, stage_object_outside_tables, id="ignored"
            ),
            pytest.param(
                IngestOutcome.LAYOUT_VIOLATION,
                stage_misplaced_object,
                id="layout-violation",
            ),
        ],
    )
    def test_acknowledges_outcomes_other_than_retry(
        self,
        harness: IngestHarness,
        ingest_log: IngestLog,
        outcome: IngestOutcome,
        stage: Stager,
    ) -> None:
        version = stage(harness.memory)

        response = harness.handle(
            sqs_record("message-1", created_notification(version))
        )

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "outcomes") == {outcome.value: 1}
        assert failed_ids(response) == []

    @pytest.mark.parametrize("removal_of", REMOVED_SHAPES)
    def test_acknowledges_the_removal_of_a_registered_object(
        self, harness: IngestHarness, removal_of: RemovalNotificationOf
    ) -> None:
        version = put_inventory_object(harness.memory)
        harness.handle(sqs_record("message-1", created_notification(version)))
        harness.memory.objects.delete(version.key)

        response = harness.handle(sqs_record("message-2", removal_of(version.key)))

        assert failed_ids(response) == []
        assert EventType.PARTITION_EMPTY_CANDIDATE in harness.published_types()

    @pytest.mark.parametrize("removal_of", REMOVED_SHAPES)
    def test_acknowledges_the_removal_of_an_object_outside_every_table(
        self, harness: IngestHarness, removal_of: RemovalNotificationOf
    ) -> None:
        unrelated = ObjectKey(BUCKET, "elsewhere/part-0.parquet")

        response = harness.handle(sqs_record("message-1", removal_of(unrelated)))

        assert failed_ids(response) == []
        assert harness.memory.log.published == ()


class TestSqsBatchIngestBatchFailure:
    def test_reports_every_record_when_the_batch_fails(
        self, harness: IngestHarness
    ) -> None:
        records = mixed_batch(harness.memory)
        harness.batches.fail_with(RuntimeError("catalog offline"))

        response = harness.handle(*records)

        assert failed_ids(response) == [
            GOOD_ID,
            UNDECODABLE_ID,
            TEST_EVENT_ID,
            RETRY_ID,
            LAST_ID,
        ]

    def test_logs_an_error_with_the_exception_and_the_record_count(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        records = mixed_batch(harness.memory)
        harness.batches.fail_with(RuntimeError("catalog offline"))

        harness.handle(*records)

        error = ingest_log.single(BATCH_FAILED_MESSAGE)
        assert error.levelno == logging.ERROR
        assert error.exc_info is not None
        assert isinstance(error.exc_info[1], RuntimeError)
        assert extra_of(error, "records") == 5

    def test_logs_the_summary_with_no_outcomes(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        records = mixed_batch(harness.memory)
        harness.batches.fail_with(RuntimeError("catalog offline"))

        harness.handle(*records)

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "records") == 5
        assert extra_of(summary, "failures") == 5
        assert extra_of(summary, "outcomes") == {}

    def test_does_not_log_a_batch_failure_for_an_undecodable_record(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        harness.handle(sqs_record("message-1", NOT_JSON))

        assert ingest_log.records(BATCH_FAILED_MESSAGE) == []


class TestSqsBatchIngestSummaryLog:
    def test_counts_records_events_failures_and_outcomes(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        records = mixed_batch(harness.memory)

        harness.handle(*records)

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert summary.levelno == logging.INFO
        assert extra_of(summary, "records") == 5
        assert extra_of(summary, "events") == 3
        assert extra_of(summary, "failures") == 2
        assert extra_of(summary, "outcomes") == {"busy": 1, "registered": 2}

    def test_lists_outcomes_sorted_by_outcome_value(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        busy = put_inventory_object(harness.memory, "part-0.parquet")
        free = put_inventory_object(harness.memory, "part-1.parquet")
        hold_lease(harness.memory, busy)

        harness.handle(
            sqs_record("message-1", created_notification(free)),
            sqs_record("message-2", created_notification(busy)),
        )

        outcomes = extra_of(ingest_log.single(BATCH_HANDLED_MESSAGE), "outcomes")
        assert isinstance(outcomes, Mapping)
        assert list(outcomes) == ["busy", "registered"]

    def test_counts_a_shared_object_as_registered_and_duplicate(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        body = created_notification(put_inventory_object(harness.memory))

        harness.handle(sqs_record("message-1", body), sqs_record("message-2", body))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "events") == 2
        assert extra_of(summary, "failures") == 0
        assert extra_of(summary, "outcomes") == {"duplicate": 1, "registered": 1}

    def test_logs_one_summary_per_handled_batch(
        self, harness: IngestHarness, ingest_log: IngestLog
    ) -> None:
        harness.handle(sqs_record("message-1", NOT_JSON))
        harness.handle(sqs_record("message-2", NOT_JSON))

        assert len(ingest_log.records(BATCH_HANDLED_MESSAGE)) == 2


class TestSqsBatchIngestEventShape:
    def test_answers_an_empty_batch_without_failures(
        self, harness: IngestHarness
    ) -> None:
        response = harness.ingest.handle({"Records": []})

        assert response == {"batchItemFailures": []}
        assert harness.batches.batches == []

    @pytest.mark.parametrize(
        ("event", "complaint"),
        [
            pytest.param({}, "Records", id="missing-records"),
            pytest.param({"Records": "message-1"}, "Records", id="records-is-text"),
            pytest.param(
                {"Records": {"messageId": "message-1"}},
                "Records",
                id="records-is-a-mapping",
            ),
            pytest.param({"Records": None}, "Records", id="records-is-null"),
            pytest.param(
                {"Records": ["message-1"]}, "(?i)record", id="record-is-not-a-mapping"
            ),
            pytest.param(
                {"Records": [{"body": NOT_JSON}]},
                "messageId",
                id="record-without-message-id",
            ),
            pytest.param(
                {"Records": [sqs_record("", NOT_JSON)]},
                "messageId",
                id="empty-message-id",
            ),
            pytest.param(
                {"Records": [sqs_record("   ", NOT_JSON)]},
                "messageId",
                id="blank-message-id",
            ),
            pytest.param(
                {"Records": [{"messageId": 7, "body": NOT_JSON}]},
                "messageId",
                id="message-id-is-not-text",
            ),
        ],
    )
    def test_rejects_an_event_that_is_not_an_sqs_batch(
        self, harness: IngestHarness, event: Mapping[str, object], complaint: str
    ) -> None:
        with pytest.raises(IngestEventError, match=complaint):
            harness.ingest.handle(event)

    def test_ingests_nothing_when_a_later_record_has_no_message_id(
        self, harness: IngestHarness
    ) -> None:
        version = put_inventory_object(harness.memory)
        event = sqs_event(
            sqs_record("message-1", created_notification(version)),
            {"body": NOT_JSON},
        )

        with pytest.raises(IngestEventError):
            harness.ingest.handle(event)

        assert harness.batches.batches == []
        assert harness.memory.log.published == ()


class TestIngestHandler:
    def test_ingests_with_the_installed_runtime(
        self, memory: InMemoryPorts, installed_runtime: CrawlioRuntime
    ) -> None:
        version = put_inventory_object(memory)
        event = sqs_event(sqs_record("message-1", created_notification(version)))

        response = handler(event, CONTEXT)

        assert response == {"batchItemFailures": []}
        assert published_types(memory.log) == BOOTSTRAP_EVENT_TYPES

    def test_reports_the_failing_records(
        self, installed_runtime: CrawlioRuntime
    ) -> None:
        event = sqs_event(sqs_record("message-1", NOT_JSON))

        response = handler(event, CONTEXT)

        assert failed_ids(response) == ["message-1"]

    def test_reads_the_installed_runtime_on_every_call(
        self, memory: InMemoryPorts, installed_runtime: CrawlioRuntime
    ) -> None:
        first = put_inventory_object(memory, "part-0.parquet")
        handler(
            sqs_event(sqs_record("message-1", created_notification(first))), CONTEXT
        )
        other_memory = new_memory_ports()
        LAMBDA_RUNTIME.use(other_memory.runtime(bootstrapping_config()))
        second = put_inventory_object(other_memory, "part-1.parquet")

        response = handler(
            sqs_event(sqs_record("message-2", created_notification(second))), CONTEXT
        )

        assert failed_ids(response) == []
        assert published_types(memory.log) == BOOTSTRAP_EVENT_TYPES
        assert published_types(other_memory.log) == BOOTSTRAP_EVENT_TYPES

    def test_rejects_an_event_that_is_not_an_sqs_batch(
        self, installed_runtime: CrawlioRuntime
    ) -> None:
        with pytest.raises(IngestEventError):
            handler({}, CONTEXT)

    def test_begins_the_invocation_deadline_from_the_context(
        self, installed_runtime: CrawlioRuntime
    ) -> None:
        context = FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS)

        handler(sqs_event(), context)

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=FIRST_INVOCATION_MILLISECONDS
        )

    def test_follows_the_context_of_the_latest_invocation(
        self, installed_runtime: CrawlioRuntime
    ) -> None:
        handler(sqs_event(), FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        handler(sqs_event(), FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=SECOND_INVOCATION_MILLISECONDS
        )

    def test_follows_the_context_of_the_invocation_after_one_that_rejected_its_event(
        self, installed_runtime: CrawlioRuntime
    ) -> None:
        with pytest.raises(IngestEventError):
            handler({}, FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        response = handler(
            sqs_event(), FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS)
        )

        assert response == {"batchItemFailures": []}
        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=SECOND_INVOCATION_MILLISECONDS
        )


class TestInvocationStart:
    @pytest.mark.parametrize("event_of", ANY_WELL_FORMED_EVENT)
    def test_starts_the_invocation_once_per_call(
        self, trailed_ingest: TrailedIngest, event_of: EventOf
    ) -> None:
        trailed_ingest.ingest.handle(event_of(trailed_ingest.memory))

        assert trailed_ingest.trail.entries.count(INVOCATION_STARTED) == 1

    def test_starts_the_invocation_before_decoding_and_ingesting(
        self, trailed_ingest: TrailedIngest
    ) -> None:
        trailed_ingest.ingest.handle(registrable_event(trailed_ingest.memory))

        assert trailed_ingest.trail.entries == [
            INVOCATION_STARTED,
            DECODED,
            BATCH_HANDLED,
        ]

    @pytest.mark.parametrize("event", MALFORMED_EVENTS)
    def test_starts_the_invocation_when_the_event_is_malformed(
        self, trailed_ingest: TrailedIngest, event: Mapping[str, object]
    ) -> None:
        with pytest.raises(IngestEventError):
            trailed_ingest.ingest.handle(event)

        assert trailed_ingest.trail.entries == [INVOCATION_STARTED]

    def test_starts_the_invocation_again_on_every_call(
        self, trailed_ingest: TrailedIngest
    ) -> None:
        trailed_ingest.ingest.handle(empty_event(trailed_ingest.memory))
        trailed_ingest.ingest.handle(empty_event(trailed_ingest.memory))

        assert trailed_ingest.trail.entries == [INVOCATION_STARTED] * 2

    def test_starts_the_invocation_of_the_installed_runtime(
        self,
        installed_runtime: CrawlioRuntime,
        trail: CallTrail,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        start = TrailingInvocationStart(installed_runtime, trail)
        monkeypatch.setattr(installed_runtime, "start_invocation", start)

        handler(sqs_event(), CONTEXT)

        assert trail.entries == [INVOCATION_STARTED]


class TestDisposition:
    @pytest.mark.parametrize("outcome", EVERY_OUTCOME)
    def test_reports_a_record_exactly_when_its_outcome_is_not_terminal(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        outcome: IngestOutcome,
    ) -> None:
        ingest = ingest_answering(memory, monkeypatch, outcome)
        record = created_record(memory, "message-1", "part-0.parquet")

        response = ingest.handle(sqs_event(record))

        assert failed_ids(response) == expected_failures(outcome)

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [
            pytest.param(IngestOutcome.BUSY, ["message-1"], id="busy-is-reported"),
            pytest.param(
                IngestOutcome.POISONED, ["message-1"], id="poisoned-is-reported"
            ),
            pytest.param(IngestOutcome.SUPERSEDED, [], id="superseded-is-acknowledged"),
        ],
    )
    def test_reports_busy_and_poisoned_records_but_acknowledges_superseded_ones(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        outcome: IngestOutcome,
        expected: list[str],
    ) -> None:
        ingest = ingest_answering(memory, monkeypatch, outcome)
        record = created_record(memory, "message-1", "part-0.parquet")

        response = ingest.handle(sqs_event(record))

        assert failed_ids(response) == expected

    @pytest.mark.parametrize(
        "outcomes",
        [
            pytest.param(
                (IngestOutcome.REGISTERED, IngestOutcome.POISONED),
                id="terminal-then-poisoned",
            ),
            pytest.param(
                (IngestOutcome.POISONED, IngestOutcome.REGISTERED),
                id="poisoned-then-terminal",
            ),
            pytest.param(
                (
                    IngestOutcome.POISONED,
                    IngestOutcome.BUSY,
                    IngestOutcome.SUPERSEDED,
                ),
                id="poisoned-busy-and-superseded",
            ),
        ],
    )
    def test_reports_a_record_once_whatever_its_mix_of_outcomes(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        outcomes: tuple[IngestOutcome, ...],
    ) -> None:
        ingest = ingest_answering(memory, monkeypatch, *outcomes)
        file_names = [f"part-{number}.parquet" for number in range(len(outcomes))]
        record = created_record(memory, "message-1", *file_names)

        response = ingest.handle(sqs_event(record))

        assert failed_ids(response) == ["message-1"]

    def test_reports_only_the_records_that_are_not_terminal(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ingest = ingest_answering(
            memory,
            monkeypatch,
            IngestOutcome.REGISTERED,
            IngestOutcome.POISONED,
            IngestOutcome.SUPERSEDED,
            IngestOutcome.BUSY,
        )
        records = [
            created_record(memory, f"message-{number}", f"part-{number}.parquet")
            for number in range(1, 5)
        ]

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-2", "message-4"]

    @pytest.mark.parametrize("outcome", EVERY_OUTCOME)
    def test_counts_every_outcome_and_its_failure_in_the_summary(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        outcome: IngestOutcome,
    ) -> None:
        ingest = ingest_answering(memory, monkeypatch, outcome)
        record = created_record(memory, "message-1", "part-0.parquet")

        ingest.handle(sqs_event(record))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "outcomes") == {outcome.value: 1}
        assert extra_of(summary, "failures") == len(expected_failures(outcome))

    def test_counts_busy_poisoned_and_superseded_outcomes_in_the_summary(
        self,
        memory: InMemoryPorts,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
    ) -> None:
        ingest = ingest_answering(
            memory,
            monkeypatch,
            IngestOutcome.BUSY,
            IngestOutcome.POISONED,
            IngestOutcome.POISONED,
            IngestOutcome.SUPERSEDED,
            IngestOutcome.REGISTERED,
        )
        records = [
            created_record(memory, f"message-{number}", f"part-{number}.parquet")
            for number in range(1, 6)
        ]

        ingest.handle(sqs_event(*records))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "records") == 5
        assert extra_of(summary, "events") == 5
        assert extra_of(summary, "failures") == 3
        assert extra_of(summary, "outcomes") == {
            "busy": 1,
            "poisoned": 2,
            "registered": 1,
            "superseded": 1,
        }
