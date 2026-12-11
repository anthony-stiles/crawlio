import json
import logging
from collections.abc import Iterator

import pytest
from crawlio.adapters.aws.log_sink import LogSink
from crawlio.domain.contract import TableMode
from crawlio.domain.events import Envelope, EventOrigin, LayoutViolation
from crawlio.domain.identity import ObjectKey
from crawlio.ports.event_sink import EventSink, PublishResult

from ...contracts.event_sink_contract import (
    ENVELOPE_FACTORY,
    INVENTORY,
    MOMENT,
    EventSinkContract,
    ids_of,
    stray_object_envelope,
    stray_object_envelopes,
)

LOGGER_NAME = "crawlio.test.log_sink"
COMPACT_JSON_SEPARATORS = (",", ":")
AWKWARD_REASONS = [
    pytest.param("first line\nsecond line", id="multi-line"),
    pytest.param("100% of %s and %(name)s", id="percent-signs"),
    pytest.param('quote " backslash \\ and caf\u00e9', id="quotes-and-unicode"),
]


def compact_json(envelope: Envelope) -> str:
    return json.dumps(envelope.to_dict(), separators=COMPACT_JSON_SEPARATORS)


def envelope_with_reason(reason: str) -> Envelope:
    stray_key = ObjectKey("example-lake", "lake/inventory/stray-0.tmp")
    violation = LayoutViolation(INVENTORY, stray_key, reason, MOMENT)

    return ENVELOPE_FACTORY.wrap(
        violation, TableMode.ACTIVE, EventOrigin.NOTIFICATION, "correlation-1"
    )


class CapturedRecords(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> list[str]:
        return [record.getMessage() for record in self.records]


@pytest.fixture
def captured() -> Iterator[CapturedRecords]:
    handler = CapturedRecords()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


@pytest.fixture
def sink(captured: CapturedRecords) -> LogSink:
    return LogSink(logging.getLogger(LOGGER_NAME))


class TestLogSink(EventSinkContract):
    captured: CapturedRecords

    @pytest.fixture(autouse=True)
    def bind_captured(self, captured: CapturedRecords) -> None:
        self.captured = captured

    @pytest.fixture
    def event_sink(self) -> EventSink:
        return LogSink(logging.getLogger(LOGGER_NAME))

    def delivered_ids(self, event_sink: EventSink) -> list[str]:
        return [json.loads(message)["id"] for message in self.captured.messages()]


class TestLogSinkNaming:
    def test_is_named_log_by_default(self) -> None:
        assert LogSink(logging.getLogger(LOGGER_NAME)).name == "log"

    def test_is_named_as_requested(self) -> None:
        assert LogSink(logging.getLogger(LOGGER_NAME), name="audit").name == "audit"


class TestLogSinkLogging:
    def test_logs_exactly_one_record_per_envelope(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        sink.publish(stray_object_envelopes(3))

        assert len(captured.records) == 3

    def test_logs_every_record_at_info_level(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        sink.publish(stray_object_envelopes(3))

        assert {record.levelno for record in captured.records} == {logging.INFO}

    def test_logs_through_the_logger_it_was_given(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        sink.publish([stray_object_envelope(1)])

        assert [record.name for record in captured.records] == [LOGGER_NAME]

    def test_logs_the_envelopes_in_publish_order(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        batch = stray_object_envelopes(5)

        sink.publish(batch)

        logged_ids = [json.loads(message)["id"] for message in captured.messages()]
        assert logged_ids == ids_of(batch)

    def test_logs_a_message_that_parses_back_to_the_envelope(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        envelope = stray_object_envelope(1)

        sink.publish([envelope])

        (message,) = captured.messages()
        assert json.loads(message) == envelope.to_dict()
        assert Envelope.from_dict(json.loads(message)) == envelope

    @pytest.mark.parametrize("reason", AWKWARD_REASONS)
    def test_logs_the_compact_json_of_the_envelope_on_a_single_line(
        self, sink: LogSink, captured: CapturedRecords, reason: str
    ) -> None:
        envelope = envelope_with_reason(reason)

        sink.publish([envelope])

        (message,) = captured.messages()
        assert message == compact_json(envelope)
        assert len(message.splitlines()) == 1

    def test_logs_nothing_when_there_is_nothing_to_publish(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        sink.publish(())

        assert captured.records == []

    def test_accepts_everything_even_when_the_logger_drops_the_records(
        self, sink: LogSink, captured: CapturedRecords
    ) -> None:
        logging.getLogger(LOGGER_NAME).setLevel(logging.CRITICAL)

        result = sink.publish(stray_object_envelopes(3))

        assert result == PublishResult()
        assert captured.records == []
