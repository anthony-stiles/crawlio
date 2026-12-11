import json
import logging
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import timedelta

import pytest
from crawlio.adapters.aws.s3_notifications import S3NotificationDecoder
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.handlers.ingest import (
    BatchResponse,
    IngestEventError,
    SqsBatchIngest,
    handler,
)
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME
from crawlio.handlers.memory_runtime import InMemoryPorts
from hypothesis import given, settings
from hypothesis import strategies as st

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BUCKET,
    bootstrapping_config,
    build_runtime,
    inventory_key,
    new_memory_ports,
    put_inventory_object,
)
from .sqs_fixtures import (
    S3_EVENT_TIME,
    created_notification,
    s3_test_event_notification,
    sqs_event,
    sqs_record,
    sqs_record_with_raw_body,
)

INGEST_LOGGER = "crawlio.handlers.ingest"
UNDECODABLE_MESSAGE = "undecodable notification"
BATCH_HANDLED_MESSAGE = "ingest batch handled"
CONTEXT = FakeLambdaContext()
NOT_JSON = "{not json"
SENTINEL = "sentinel-7f3a9c"
LEASE = timedelta(minutes=5)
LARGE_BATCH_SIZE = 10_000
LARGE_BATCH_BUDGET_SECONDS = 5.0
CREATED_BODY = created_notification(ObjectVersion(inventory_key(), 128, "etag-0"))
UNICODE_MESSAGE_IDS = [
    "メッセージ-1",
    "emoji-😀",
    "\u00e9",
    "e\u0301",
    " padded ",
    "tab\tinside",
    "A",
    "a",
    "\u200b",
]


def created_body_with(
    bucket: str = BUCKET,
    key: str = "lake/inventory/region=us/part-0.parquet",
    size: object = 128,
    event_time: str = S3_EVENT_TIME,
) -> str:
    return json.dumps(
        {
            "Records": [
                {
                    "eventSource": "aws:s3",
                    "eventName": "ObjectCreated:Put",
                    "eventTime": event_time,
                    "s3": {
                        "bucket": {"name": bucket},
                        "object": {"key": key, "size": size, "eTag": "etag-0"},
                    },
                }
            ]
        }
    )


LEAKY_BODIES = [
    pytest.param(f"{NOT_JSON} {SENTINEL}", id="not-json"),
    pytest.param(json.dumps({"unexpected": SENTINEL}), id="unsupported-document"),
    pytest.param(json.dumps({"Event": SENTINEL}), id="unknown-event"),
    pytest.param(json.dumps({"Type": SENTINEL, "Message": "{}"}), id="sns-type"),
    pytest.param(
        json.dumps({"Type": "Notification", "Message": SENTINEL}),
        id="sns-message-not-json",
    ),
    pytest.param(json.dumps({"source": SENTINEL}), id="eventbridge-source"),
    pytest.param(
        json.dumps({"Records": [{"eventSource": SENTINEL}]}), id="records-source"
    ),
    pytest.param(created_body_with(event_time=SENTINEL), id="records-time"),
    pytest.param(created_body_with(size=SENTINEL), id="records-size"),
    pytest.param(created_body_with(key=f"%ff{SENTINEL}"), id="records-key-encoding"),
]
UNEXPECTED_DECODER_ERRORS = [
    pytest.param(KeyError, id="key-error"),
    pytest.param(AttributeError, id="attribute-error"),
    pytest.param(ValueError, id="plain-value-error"),
    pytest.param(RuntimeError, id="runtime-error"),
]
UNREADABLE_BODIES = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="spaces"),
    pytest.param("\n\t\r\n", id="line-breaks"),
    pytest.param("\ufeff" + CREATED_BODY, id="byte-order-mark"),
    pytest.param("null", id="json-null"),
    pytest.param('"text"', id="json-text"),
    pytest.param(CREATED_BODY + CREATED_BODY, id="two-documents"),
]
NON_TEXT_BODIES = [
    pytest.param(CREATED_BODY.encode(), id="bytes"),
    pytest.param(b"", id="empty-bytes"),
    pytest.param([CREATED_BODY], id="list"),
    pytest.param(True, id="boolean"),
    pytest.param(1.5, id="float"),
]
NON_MAPPING_EVENTS = [
    pytest.param("null", id="null"),
    pytest.param("[]", id="empty-list"),
    pytest.param('[{"messageId": "message-1", "body": "{}"}]', id="list-of-records"),
    pytest.param('"Records"', id="text"),
    pytest.param("42", id="number"),
    pytest.param("true", id="boolean"),
]


class ScriptedBatch:
    def __init__(
        self,
        retried: Collection[str] = (),
        missing: Collection[str] = (),
        error: Exception | None = None,
    ) -> None:
        self._retried = frozenset(retried)
        self._missing = frozenset(missing)
        self._error = error
        self.batches: list[tuple[ObjectEvent, ...]] = []

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        self.batches.append(tuple(events))
        if self._error is not None:
            raise self._error

        return {
            event: self._outcome_of(event)
            for event in events
            if event.correlation_id not in self._missing
        }

    def _outcome_of(self, event: ObjectEvent) -> IngestOutcome:
        if event.correlation_id in self._retried:
            return IngestOutcome.RETRY

        return IngestOutcome.REGISTERED

    def correlation_ids(self) -> list[str]:
        return [event.correlation_id for event in self.batches[-1]]


class ScriptedDecoder(S3NotificationDecoder):
    def __init__(self, failures: Mapping[str, Exception]) -> None:
        self._failures = failures

    def decode(self, body: str, correlation_id: str) -> tuple[ObjectEvent, ...]:
        failure = self._failures.get(correlation_id)
        if failure is not None:
            raise failure

        return super().decode(body, correlation_id)


class IngestLog:
    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        self._caplog = caplog

    def records(self, message: str) -> list[logging.LogRecord]:
        return [
            record
            for record in self._ingest_records()
            if record.getMessage() == message
        ]

    def single(self, message: str) -> logging.LogRecord:
        [record] = self.records(message)

        return record

    def problems(self) -> list[logging.LogRecord]:
        return [
            record
            for record in self._ingest_records()
            if record.levelno >= logging.WARNING
        ]

    def everything(self) -> str:
        formatter = logging.Formatter()

        return "\n".join(
            f"{formatter.format(record)} {vars(record)!r}"
            for record in self._caplog.records
        )

    def _ingest_records(self) -> list[logging.LogRecord]:
        return [
            record for record in self._caplog.records if record.name == INGEST_LOGGER
        ]


def failed_ids(response: BatchResponse) -> list[str]:
    return [failure["itemIdentifier"] for failure in response["batchItemFailures"]]


def extra_of(record: logging.LogRecord, name: str) -> object:
    return vars(record)[name]


def message_id_of(record: logging.LogRecord) -> object:
    return vars(record).get("message_id")


def wire_event(payload: str) -> Mapping[str, object]:
    event: Mapping[str, object] = json.loads(payload)

    return event


def published_types(memory: InMemoryPorts) -> list[object]:
    return [envelope.type for envelope in memory.log.published]


def scripted_ingest(
    monkeypatch: pytest.MonkeyPatch,
    batch: ScriptedBatch,
    decoder: S3NotificationDecoder | None = None,
) -> SqsBatchIngest:
    runtime = build_runtime(new_memory_ports(), bootstrapping_config())
    monkeypatch.setattr(runtime.ingest, "handle_batch", batch)

    return SqsBatchIngest(runtime, decoder)


def created_records(*message_ids: str) -> list[dict[str, object]]:
    return [sqs_record(message_id, CREATED_BODY) for message_id in message_ids]


def retried_ids() -> list[str]:
    return [
        f"message-{number}" for number in range(LARGE_BATCH_SIZE) if number % 4 == 1
    ]


def large_batch() -> tuple[list[dict[str, object]], list[str]]:
    records: list[dict[str, object]] = []
    expected: list[str] = []
    for number in range(LARGE_BATCH_SIZE):
        message_id = f"message-{number}"
        is_undecodable = number % 4 == 0
        body = NOT_JSON if is_undecodable else CREATED_BODY
        records.append(sqs_record(message_id, body))
        if is_undecodable or number % 4 == 1:
            expected.append(message_id)

    return records, expected


@pytest.fixture
def memory() -> InMemoryPorts:
    return new_memory_ports()


@pytest.fixture
def real_ingest(memory: InMemoryPorts) -> SqsBatchIngest:
    return SqsBatchIngest(build_runtime(memory, bootstrapping_config()))


@pytest.fixture(scope="module")
def idle_ingest() -> SqsBatchIngest:
    return SqsBatchIngest(build_runtime(new_memory_ports(), bootstrapping_config()))


@pytest.fixture
def ingest_log(caplog: pytest.LogCaptureFixture) -> IngestLog:
    return IngestLog(caplog)


@pytest.fixture
def installed_runtimes() -> Iterator[None]:
    yield

    LAMBDA_RUNTIME.reset()


class TestSqsBatchIngestMissingOutcomes:
    def test_reports_a_record_whose_event_has_no_outcome(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch(retried=["message-retry"], missing=["message-lost"])
        ingest = scripted_ingest(monkeypatch, batch)
        records = created_records(
            "message-good", "message-lost", "message-retry", "message-last"
        )

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-lost", "message-retry"]

    def test_reports_every_decoded_record_when_no_outcome_comes_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = ["message-1", "message-2", "message-3"]
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(missing=ids))

        response = ingest.handle(sqs_event(*created_records(*ids)))

        assert failed_ids(response) == ids

    def test_acknowledges_a_test_event_when_no_outcome_comes_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(missing=["message-1"]))
        event = sqs_event(
            sqs_record("message-test", s3_test_event_notification()),
            *created_records("message-1"),
        )

        response = ingest.handle(event)

        assert failed_ids(response) == ["message-1"]

    def test_logs_the_record_that_has_no_outcome(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        batch = ScriptedBatch(missing=["message-lost"])
        ingest = scripted_ingest(monkeypatch, batch)

        ingest.handle(sqs_event(*created_records("message-good", "message-lost")))

        assert [message_id_of(record) for record in ingest_log.problems()] == [
            "message-lost"
        ]

    def test_logs_the_summary_counting_the_record_without_outcome_as_failed(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        batch = ScriptedBatch(retried=["message-retry"], missing=["message-lost"])
        ingest = scripted_ingest(monkeypatch, batch)
        records = created_records("message-good", "message-lost", "message-retry")

        ingest.handle(sqs_event(*records))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "records") == 3
        assert extra_of(summary, "events") == 3
        assert extra_of(summary, "failures") == 2
        assert extra_of(summary, "outcomes") == {"registered": 1, "retry": 1}


class TestSqsBatchIngestDecoderBugs:
    @pytest.mark.parametrize("error_type", UNEXPECTED_DECODER_ERRORS)
    def test_reports_a_record_whose_decoder_raises_an_unexpected_error(
        self, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception]
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": error_type("decoder bug")})
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(), decoder)
        records = created_records("message-good", "message-bug", "message-last")

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-bug"]

    @pytest.mark.parametrize("error_type", UNEXPECTED_DECODER_ERRORS)
    def test_still_ingests_the_other_records(
        self, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception]
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": error_type("decoder bug")})
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch, decoder)
        records = created_records("message-good", "message-bug", "message-last")

        ingest.handle(sqs_event(*records))

        assert batch.correlation_ids() == ["message-good", "message-last"]

    def test_keeps_reporting_retry_records_next_to_a_decoder_bug(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": KeyError("decoder bug")})
        batch = ScriptedBatch(retried=["message-retry"])
        ingest = scripted_ingest(monkeypatch, batch, decoder)
        records = created_records("message-bug", "message-retry", "message-last")

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-bug", "message-retry"]

    @pytest.mark.parametrize("error_type", UNEXPECTED_DECODER_ERRORS)
    def test_logs_an_error_with_the_exception_and_the_message_id(
        self,
        monkeypatch: pytest.MonkeyPatch,
        ingest_log: IngestLog,
        error_type: type[Exception],
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": error_type("decoder bug")})
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(), decoder)

        ingest.handle(sqs_event(*created_records("message-good", "message-bug")))

        [problem] = ingest_log.problems()
        assert problem.levelno == logging.ERROR
        assert message_id_of(problem) == "message-bug"
        assert problem.exc_info is not None
        assert isinstance(problem.exc_info[1], error_type)

    def test_does_not_ingest_when_every_decoder_call_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decoder = ScriptedDecoder(
            {"message-1": KeyError("a"), "message-2": KeyError("b")}
        )
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch, decoder)

        response = ingest.handle(sqs_event(*created_records("message-1", "message-2")))

        assert failed_ids(response) == ["message-1", "message-2"]
        assert batch.batches == []

    def test_logs_the_summary_counting_the_decoder_bug_as_a_failure(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": KeyError("decoder bug")})
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(), decoder)
        records = created_records("message-good", "message-bug", "message-last")

        ingest.handle(sqs_event(*records))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "records") == 3
        assert extra_of(summary, "events") == 2
        assert extra_of(summary, "failures") == 1
        assert extra_of(summary, "outcomes") == {"registered": 2}


class TestSqsBatchIngestRepeatedMessageIds:
    def test_reports_each_repeated_message_id_once_when_the_batch_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch(error=RuntimeError("catalog offline"))
        ingest = scripted_ingest(monkeypatch, batch)
        records = created_records("message-a", "message-b", "message-a", "message-b")

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-a", "message-b"]

    @pytest.mark.parametrize("decodable_first", [True, False])
    def test_reports_the_message_id_once_when_only_one_copy_decodes(
        self, monkeypatch: pytest.MonkeyPatch, decodable_first: bool
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())
        copies = [
            sqs_record("message-1", CREATED_BODY),
            sqs_record("message-1", NOT_JSON),
        ]
        records = copies if decodable_first else copies[::-1]

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-1"]

    @pytest.mark.parametrize("decodable_first", [True, False])
    def test_still_ingests_the_copy_that_decodes(
        self, monkeypatch: pytest.MonkeyPatch, decodable_first: bool
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)
        copies = [
            sqs_record("message-1", CREATED_BODY),
            sqs_record("message-1", NOT_JSON),
        ]
        records = copies if decodable_first else copies[::-1]

        ingest.handle(sqs_event(*records))

        assert batch.correlation_ids() == ["message-1"]

    def test_counts_a_repeated_failing_message_id_once_in_the_summary(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())
        records = [sqs_record("message-1", NOT_JSON), sqs_record("message-1", NOT_JSON)]

        ingest.handle(sqs_event(*records))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "records") == 2
        assert extra_of(summary, "failures") == 1

    def test_acknowledges_two_identical_records_of_the_same_message_id(
        self, memory: InMemoryPorts, real_ingest: SqsBatchIngest
    ) -> None:
        body = created_notification(put_inventory_object(memory))

        response = real_ingest.handle(
            sqs_event(sqs_record("message-1", body), sqs_record("message-1", body))
        )

        assert failed_ids(response) == []
        assert published_types(memory) == BOOTSTRAP_EVENT_TYPES


class TestSqsBatchIngestIdenticalEvents:
    def test_registers_an_object_listed_twice_in_one_notification_once(
        self, memory: InMemoryPorts, real_ingest: SqsBatchIngest
    ) -> None:
        version = put_inventory_object(memory)
        body = created_notification(version, version)

        response = real_ingest.handle(sqs_event(sqs_record("message-1", body)))

        assert failed_ids(response) == []
        assert published_types(memory) == BOOTSTRAP_EVENT_TYPES

    def test_reports_a_record_once_when_its_repeated_object_must_be_retried(
        self, memory: InMemoryPorts, real_ingest: SqsBatchIngest
    ) -> None:
        version = put_inventory_object(memory)
        memory.receipts.claim(version, LEASE)
        body = created_notification(version, version)

        response = real_ingest.handle(sqs_event(sqs_record("message-1", body)))

        assert failed_ids(response) == ["message-1"]


class TestSqsBatchIngestUnreadableBodies:
    @pytest.mark.parametrize("body", UNREADABLE_BODIES)
    def test_reports_the_record_instead_of_failing_the_invocation(
        self, monkeypatch: pytest.MonkeyPatch, body: str
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())

        response = ingest.handle(sqs_event(sqs_record("message-1", body)))

        assert failed_ids(response) == ["message-1"]

    @pytest.mark.parametrize("body", UNREADABLE_BODIES)
    def test_logs_one_warning_for_the_record(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog, body: str
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())

        ingest.handle(sqs_event(sqs_record("message-1", body)))

        warning = ingest_log.single(UNDECODABLE_MESSAGE)
        assert warning.levelno == logging.WARNING
        assert extra_of(warning, "message_id") == "message-1"

    @pytest.mark.parametrize("body", UNREADABLE_BODIES)
    def test_still_ingests_the_neighbouring_records(
        self, monkeypatch: pytest.MonkeyPatch, body: str
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)
        records = [
            sqs_record("message-before", CREATED_BODY),
            sqs_record("message-1", body),
            sqs_record("message-after", CREATED_BODY),
        ]

        ingest.handle(sqs_event(*records))

        assert batch.correlation_ids() == ["message-before", "message-after"]

    @pytest.mark.parametrize("body", NON_TEXT_BODIES)
    def test_reports_a_record_whose_body_is_not_text(
        self, monkeypatch: pytest.MonkeyPatch, body: object
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)

        response = ingest.handle(sqs_event(sqs_record_with_raw_body("message-1", body)))

        assert failed_ids(response) == ["message-1"]
        assert batch.batches == []

    def test_acknowledges_a_notification_padded_with_whitespace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)
        padded = f" \n\t{CREATED_BODY}\r\n "

        response = ingest.handle(sqs_event(sqs_record("message-1", padded)))

        assert failed_ids(response) == []
        assert batch.correlation_ids() == ["message-1"]


class TestSqsBatchIngestTestEventNeighbours:
    def test_acknowledges_a_test_event_next_to_an_undecodable_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)
        records = [
            sqs_record("message-test", s3_test_event_notification()),
            sqs_record("message-bad", NOT_JSON),
        ]

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-bad"]
        assert batch.batches == []

    def test_logs_the_summary_of_a_batch_without_events(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())
        records = [
            sqs_record("message-test", s3_test_event_notification()),
            sqs_record("message-bad", NOT_JSON),
        ]

        ingest.handle(sqs_event(*records))

        summary = ingest_log.single(BATCH_HANDLED_MESSAGE)
        assert extra_of(summary, "records") == 2
        assert extra_of(summary, "events") == 0
        assert extra_of(summary, "failures") == 1
        assert extra_of(summary, "outcomes") == {}

    def test_acknowledges_a_test_event_next_to_a_retried_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch(retried=["message-retry"])
        ingest = scripted_ingest(monkeypatch, batch)
        records = [
            sqs_record("message-test", s3_test_event_notification()),
            sqs_record("message-retry", CREATED_BODY),
        ]

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-retry"]

    def test_acknowledges_a_test_event_next_to_a_decoder_bug(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": KeyError("decoder bug")})
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(), decoder)
        records = [
            sqs_record("message-test", s3_test_event_notification()),
            sqs_record("message-bug", CREATED_BODY),
        ]

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == ["message-bug"]


class TestSqsBatchIngestMessageIds:
    def test_reports_message_ids_verbatim_and_in_record_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())
        records = [
            sqs_record(message_id, NOT_JSON) for message_id in UNICODE_MESSAGE_IDS
        ]

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == UNICODE_MESSAGE_IDS

    def test_correlates_events_with_the_verbatim_message_ids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)

        ingest.handle(sqs_event(*created_records(*UNICODE_MESSAGE_IDS)))

        assert batch.correlation_ids() == UNICODE_MESSAGE_IDS

    def test_reports_the_message_ids_of_a_failed_batch_verbatim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch(error=RuntimeError("catalog offline"))
        ingest = scripted_ingest(monkeypatch, batch)

        response = ingest.handle(sqs_event(*created_records(*UNICODE_MESSAGE_IDS)))

        assert failed_ids(response) == UNICODE_MESSAGE_IDS

    @settings(max_examples=100)
    @given(
        message_ids=st.lists(
            st.text(min_size=1).filter(lambda text: text.strip() != ""),
            min_size=1,
            max_size=6,
            unique=True,
        )
    )
    def test_reports_any_non_blank_message_id_verbatim(
        self, idle_ingest: SqsBatchIngest, message_ids: list[str]
    ) -> None:
        records = [sqs_record(message_id, NOT_JSON) for message_id in message_ids]

        response = idle_ingest.handle(sqs_event(*records))

        assert failed_ids(response) == message_ids

    @pytest.mark.parametrize("message_id", ["\u00a0", "\u2003", "\x1c", "\n"])
    def test_rejects_a_message_id_made_of_unicode_whitespace(
        self, idle_ingest: SqsBatchIngest, message_id: str
    ) -> None:
        with pytest.raises(IngestEventError, match="messageId"):
            idle_ingest.handle(sqs_event(sqs_record(message_id, CREATED_BODY)))


class TestSqsBatchIngestEventShape:
    @pytest.mark.parametrize("payload", NON_MAPPING_EVENTS)
    def test_rejects_an_event_that_is_not_a_mapping(
        self, idle_ingest: SqsBatchIngest, payload: str
    ) -> None:
        with pytest.raises(IngestEventError):
            idle_ingest.handle(wire_event(payload))

    @pytest.mark.parametrize("payload", NON_MAPPING_EVENTS)
    def test_rejects_a_non_mapping_event_through_the_handler(
        self, memory: InMemoryPorts, installed_runtimes: None, payload: str
    ) -> None:
        LAMBDA_RUNTIME.use(memory.runtime(bootstrapping_config()))

        with pytest.raises(IngestEventError):
            handler(wire_event(payload), CONTEXT)

    def test_rejects_records_given_as_a_tuple(
        self, idle_ingest: SqsBatchIngest
    ) -> None:
        event = {"Records": (sqs_record("message-1", CREATED_BODY),)}

        with pytest.raises(IngestEventError, match="Records"):
            idle_ingest.handle(event)

    def test_ingests_nothing_when_the_only_record_has_no_message_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        batch = ScriptedBatch()
        ingest = scripted_ingest(monkeypatch, batch)

        with pytest.raises(IngestEventError, match="messageId"):
            ingest.handle({"Records": [{"body": CREATED_BODY}]})

        assert batch.batches == []

    def test_rejects_a_record_whose_message_id_is_null(
        self, idle_ingest: SqsBatchIngest
    ) -> None:
        record = {"messageId": None, "body": CREATED_BODY}

        with pytest.raises(IngestEventError, match="messageId"):
            idle_ingest.handle({"Records": [record]})

    def test_names_the_position_of_the_record_that_has_no_message_id(
        self, idle_ingest: SqsBatchIngest
    ) -> None:
        records = [sqs_record("message-1", NOT_JSON), {"body": CREATED_BODY}]

        with pytest.raises(IngestEventError, match=r"Records\[1\]"):
            idle_ingest.handle({"Records": records})

    def test_ignores_fields_of_the_event_other_than_records(
        self, idle_ingest: SqsBatchIngest
    ) -> None:
        event = {"Records": [sqs_record("message-1", NOT_JSON)], "extra": object()}

        response = idle_ingest.handle(event)

        assert failed_ids(response) == ["message-1"]


class TestSqsBatchIngestInvocations:
    def test_carries_no_failure_over_to_the_next_invocation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())

        first = ingest.handle(sqs_event(sqs_record("message-1", NOT_JSON)))
        second = ingest.handle(sqs_event(*created_records("message-1")))

        assert failed_ids(first) == ["message-1"]
        assert failed_ids(second) == []

    def test_carries_no_batch_failure_over_to_the_next_invocation(
        self, memory: InMemoryPorts, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = build_runtime(memory, bootstrapping_config())
        ingest = SqsBatchIngest(runtime)
        version = put_inventory_object(memory)
        event = sqs_event(sqs_record("message-1", created_notification(version)))
        with monkeypatch.context() as failing:
            failing.setattr(
                runtime.ingest, "handle_batch", ScriptedBatch(error=RuntimeError("x"))
            )
            first = ingest.handle(event)

        second = ingest.handle(event)

        assert failed_ids(first) == ["message-1"]
        assert failed_ids(second) == []
        assert published_types(memory) == BOOTSTRAP_EVENT_TYPES


class TestIngestHandlerRuntimeSwap:
    def test_serves_the_next_invocation_from_the_runtime_installed_after_a_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        installed_runtimes: None,
    ) -> None:
        failing_memory = new_memory_ports()
        failing = failing_memory.runtime(bootstrapping_config())
        monkeypatch.setattr(
            failing.ingest, "handle_batch", ScriptedBatch(error=RuntimeError("down"))
        )
        healthy_memory = new_memory_ports()
        version = put_inventory_object(healthy_memory)
        event = sqs_event(sqs_record("message-1", created_notification(version)))
        LAMBDA_RUNTIME.use(failing)
        first = handler(event, CONTEXT)
        LAMBDA_RUNTIME.use(healthy_memory.runtime(bootstrapping_config()))

        second = handler(event, CONTEXT)

        assert failed_ids(first) == ["message-1"]
        assert failed_ids(second) == []
        assert published_types(healthy_memory) == BOOTSTRAP_EVENT_TYPES
        assert published_types(failing_memory) == []


class TestSqsBatchIngestLogHygiene:
    @pytest.mark.parametrize("body", LEAKY_BODIES)
    def test_does_not_echo_payload_text_of_an_undecodable_notification(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog, body: str
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())

        response = ingest.handle(sqs_event(sqs_record("message-1", body)))

        assert failed_ids(response) == ["message-1"]
        assert SENTINEL not in ingest_log.everything()

    def test_does_not_log_the_object_keys_of_ingested_notifications(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        ingest = scripted_ingest(monkeypatch, ScriptedBatch())
        body = created_body_with(key=f"lake/inventory/region=us/{SENTINEL}.parquet")

        ingest.handle(sqs_event(sqs_record("message-1", body)))

        assert SENTINEL not in ingest_log.everything()

    def test_does_not_log_the_object_keys_of_a_failed_batch(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        batch = ScriptedBatch(error=RuntimeError("catalog offline"))
        ingest = scripted_ingest(monkeypatch, batch)
        body = created_body_with(key=f"lake/inventory/region=us/{SENTINEL}.parquet")

        ingest.handle(sqs_event(sqs_record("message-1", body)))

        assert SENTINEL not in ingest_log.everything()

    def test_does_not_log_the_body_of_a_record_the_decoder_could_not_handle(
        self, monkeypatch: pytest.MonkeyPatch, ingest_log: IngestLog
    ) -> None:
        decoder = ScriptedDecoder({"message-bug": KeyError("decoder bug")})
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(), decoder)
        body = created_body_with(key=f"lake/inventory/region=us/{SENTINEL}.parquet")

        ingest.handle(sqs_event(sqs_record("message-bug", body)))

        assert SENTINEL not in ingest_log.everything()


class TestSqsBatchIngestLargeBatches:
    def test_reports_the_failures_of_ten_thousand_records_in_record_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        records, expected = large_batch()
        batch = ScriptedBatch(retried=retried_ids())
        ingest = scripted_ingest(monkeypatch, batch)

        response = ingest.handle(sqs_event(*records))

        assert failed_ids(response) == expected
        assert len(batch.batches) == 1
        assert len(batch.batches[0]) == LARGE_BATCH_SIZE * 3 // 4

    def test_handles_ten_thousand_records_within_the_time_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        records, _ = large_batch()
        ingest = scripted_ingest(monkeypatch, ScriptedBatch(retried=retried_ids()))
        event = sqs_event(*records)

        started = time.perf_counter()
        ingest.handle(event)
        elapsed = time.perf_counter() - started

        assert elapsed < LARGE_BATCH_BUDGET_SECONDS

    def test_reports_ten_thousand_records_of_a_failed_batch_within_the_time_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = [f"message-{number}" for number in range(LARGE_BATCH_SIZE)]
        batch = ScriptedBatch(error=RuntimeError("catalog offline"))
        ingest = scripted_ingest(monkeypatch, batch)
        event = sqs_event(*created_records(*ids))

        started = time.perf_counter()
        response = ingest.handle(event)
        elapsed = time.perf_counter() - started

        assert failed_ids(response) == ids
        assert elapsed < LARGE_BATCH_BUDGET_SECONDS
