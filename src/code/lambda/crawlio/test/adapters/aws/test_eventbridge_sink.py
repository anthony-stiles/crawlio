import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import cast

import boto3
import pytest
from botocore.exceptions import (
    BotoCoreError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.stub import Stubber
from crawlio.adapters.aws.eventbridge_sink import EventBridgeSink
from crawlio.domain.contract import TableMode
from crawlio.domain.events import (
    Envelope,
    EventOrigin,
    EventType,
    LayoutViolation,
    ObjectRejected,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.ports.event_sink import EventSink, PublishResult
from moto import mock_aws
from mypy_boto3_events import EventBridgeClient
from mypy_boto3_events.type_defs import PutEventsRequestEntryTypeDef
from mypy_boto3_sqs import SQSClient
from mypy_boto3_sqs.type_defs import MessageTypeDef

from ...contracts.event_sink_contract import (
    BATCH_BEYOND_ONE_REQUEST,
    ENVELOPE_FACTORY,
    EVENTBRIDGE_REQUEST_SIZE,
    INVENTORY,
    MOMENT,
    EventSinkContract,
    ids_of,
    stray_object_envelope,
    stray_object_envelopes,
)

BUS_NAME = "crawlio-events"
MISSING_BUS_NAME = "crawlio-missing-events"
QUEUE_NAME = "crawlio-events-delivery"
RULE_NAME = "crawlio-events-to-queue"
TARGET_ID = "delivery-queue"
ENDPOINT_URL = "https://events.us-east-1.amazonaws.com"
SINK_LOGGER_NAME = "crawlio.adapters.aws.eventbridge_sink"
EVENT_SOURCE = "crawlio"
COMPACT_JSON_SEPARATORS = (",", ":")
KIBIBYTE = 1024
PREVIOUS_REQUEST_CAP_BYTES = 256 * KIBIBYTE
MAX_REQUEST_BYTES = 1_048_576
MID_SIZE_ENVELOPE_BYTES = 300 * KIBIBYTE
LARGE_ENVELOPE_BYTES = 400 * KIBIBYTE
HALF_REQUEST_BYTES = MAX_REQUEST_BYTES // 2
SMALL_ENVELOPE_BYTES = 2 * KIBIBYTE
STANDARD_RECORD_FIELDS = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}
DOCUMENTED_EVENT_TYPES = [
    "PartitionAvailable",
    "SchemaChanged",
    "SchemaChangeProposed",
    "SchemaQuarantined",
    "ObjectRejected",
    "PartitionEmptyCandidate",
    "PartitionRemoved",
    "LayoutViolation",
]
SHORT_RESPONSE_PARAMETERS = [
    pytest.param(
        [None, "InternalFailure", None, "ThrottlingException", None, None],
        {1, 3, 6, 7, 8, 9},
        id="rejected-and-unanswered",
    ),
    pytest.param([None] * 6, {6, 7, 8, 9}, id="accepted-and-unanswered"),
    pytest.param([None] * 9, {9}, id="only-the-last-unanswered"),
    pytest.param(["InternalFailure"], set(range(10)), id="only-the-first-answered"),
]
EXTRA_ENTRY_PARAMETERS = [
    pytest.param([None, None, None, None], set(), id="extra-accepted-entries"),
    pytest.param(
        [None, "InternalFailure", "InternalFailure", "ThrottlingException"],
        {1},
        id="extra-rejected-entries",
    ),
]
REJECTED_ENTRY_ERROR_CODES = [
    None,
    "InternalFailure",
    None,
    "ThrottlingException",
    None,
]
WHOLE_CALL_ERROR_PARAMETERS = [
    pytest.param("ThrottlingException", 400, id="throttled"),
    pytest.param("InternalException", 500, id="internal-error"),
    pytest.param("AccessDeniedException", 403, id="access-denied"),
]
UNREACHABLE_ERRORS = [
    pytest.param(EndpointConnectionError(endpoint_url=ENDPOINT_URL), id="unreachable"),
    pytest.param(ReadTimeoutError(endpoint_url=ENDPOINT_URL), id="timed-out"),
]


def detail_text(envelope: Envelope) -> str:
    return json.dumps(envelope.to_dict(), separators=COMPACT_JSON_SEPARATORS)


def entry_size(envelope: Envelope) -> int:
    texts = (EVENT_SOURCE, envelope.type.value, detail_text(envelope))

    return sum(len(text.encode()) for text in texts)


def expected_entry(envelope: Envelope) -> PutEventsRequestEntryTypeDef:
    return {
        "Source": EVENT_SOURCE,
        "DetailType": envelope.type.value,
        "Detail": detail_text(envelope),
        "EventBusName": BUS_NAME,
    }


def entries_of(envelopes: Sequence[Envelope]) -> list[PutEventsRequestEntryTypeDef]:
    return [expected_entry(envelope) for envelope in envelopes]


def request_params(envelopes: Sequence[Envelope]) -> dict[str, object]:
    return {"Entries": entries_of(envelopes)}


def envelope_with_reason(reason: str, number: int = 0) -> Envelope:
    stray_key = ObjectKey("example-lake", f"lake/inventory/stray-{number}.tmp")
    violation = LayoutViolation(INVENTORY, stray_key, reason, MOMENT)

    return ENVELOPE_FACTORY.wrap(
        violation, TableMode.ACTIVE, EventOrigin.NOTIFICATION, "correlation-1"
    )


def envelope_of_size(entry_bytes: int, number: int = 0) -> Envelope:
    one_character_size = entry_size(envelope_with_reason("x", number))
    reason_length = entry_bytes - one_character_size + 1

    return envelope_with_reason("x" * reason_length, number)


def rejected_object_envelope() -> Envelope:
    rejected_key = ObjectKey("example-lake", "lake/inventory/part-0.parquet")
    rejection = ObjectRejected(
        INVENTORY, ObjectVersion(rejected_key, 1024, "abc123"), "unreadable", MOMENT
    )

    return ENVELOPE_FACTORY.wrap(
        rejection, TableMode.ACTIVE, EventOrigin.RECONCILE, "run-1"
    )


def consecutive_groups(
    envelopes: Sequence[Envelope], group_sizes: Sequence[int]
) -> list[Sequence[Envelope]]:
    groups: list[Sequence[Envelope]] = []
    start = 0
    for group_size in group_sizes:
        groups.append(envelopes[start : start + group_size])
        start += group_size

    return groups


def put_events_response(error_codes: Sequence[str | None]) -> dict[str, object]:
    entries = [
        {"EventId": f"event-{index}"}
        if error_code is None
        else {"ErrorCode": error_code, "ErrorMessage": f"{error_code} at {index}"}
        for index, error_code in enumerate(error_codes)
    ]
    failed_entry_count = sum(error_code is not None for error_code in error_codes)

    return {"FailedEntryCount": failed_entry_count, "Entries": entries}


def accepted_response(entry_count: int) -> dict[str, object]:
    return put_events_response([None] * entry_count)


def stub_accepted_requests(
    stubber: Stubber, groups: Sequence[Sequence[Envelope]]
) -> None:
    for group in groups:
        stubber.add_response(
            "put_events", accepted_response(len(group)), request_params(group)
        )


def sink_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == SINK_LOGGER_NAME and record.levelno == logging.WARNING
    ]


def logged_values(record: logging.LogRecord) -> str:
    return " ".join(str(value) for value in vars(record).values())


def extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        name: value
        for name, value in vars(record).items()
        if name not in STANDARD_RECORD_FIELDS
    }


def envelope_of_type(event_type: EventType) -> Envelope:
    return replace(stray_object_envelope(0), type=event_type)


def response_without_entries(failed_entry_count: int) -> dict[str, object]:
    return {"FailedEntryCount": failed_entry_count, "Entries": []}


class FakeEventsClient:
    def __init__(self, failures: Mapping[int, BotoCoreError] | None = None) -> None:
        self.requests: list[list[PutEventsRequestEntryTypeDef]] = []
        self._failures = failures or {}

    def put_events(
        self, *, Entries: Sequence[PutEventsRequestEntryTypeDef]
    ) -> dict[str, object]:
        request_number = len(self.requests)
        self.requests.append(list(Entries))
        if request_number in self._failures:
            raise self._failures[request_number]

        return accepted_response(len(Entries))


def sink_over(fake_client: FakeEventsClient) -> EventBridgeSink:
    return EventBridgeSink(cast("EventBridgeClient", fake_client), BUS_NAME)


@dataclass(frozen=True, slots=True)
class DeliveredEvent:
    source: str
    detail_type: str
    envelope: Envelope


def delivered_event_from(body: str) -> DeliveredEvent:
    event = json.loads(body)

    return DeliveredEvent(
        event["source"], event["detail-type"], Envelope.from_dict(event["detail"])
    )


@dataclass(frozen=True, slots=True)
class MotoDelivery:
    events_client: EventBridgeClient
    sqs_client: SQSClient
    queue_url: str

    @classmethod
    def create(cls, session: boto3.Session) -> MotoDelivery:
        events_client = session.client("events")
        sqs_client = session.client("sqs")
        queue_url = sqs_client.create_queue(QueueName=QUEUE_NAME)["QueueUrl"]
        events_client.create_event_bus(Name=BUS_NAME)
        events_client.put_rule(
            Name=RULE_NAME,
            EventBusName=BUS_NAME,
            EventPattern=json.dumps({"source": [EVENT_SOURCE]}),
        )
        queue_arn = sqs_client.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        events_client.put_targets(
            Rule=RULE_NAME,
            EventBusName=BUS_NAME,
            Targets=[{"Id": TARGET_ID, "Arn": queue_arn}],
        )

        return cls(events_client, sqs_client, queue_url)

    def delivered_events(self) -> list[DeliveredEvent]:
        events: list[DeliveredEvent] = []
        while messages := self._receive_messages():
            events.extend(delivered_event_from(message["Body"]) for message in messages)
            self._delete_messages(messages)

        return events

    def _receive_messages(self) -> list[MessageTypeDef]:
        response = self.sqs_client.receive_message(
            QueueUrl=self.queue_url, MaxNumberOfMessages=EVENTBRIDGE_REQUEST_SIZE
        )

        return response.get("Messages", [])

    def _delete_messages(self, messages: Sequence[MessageTypeDef]) -> None:
        self.sqs_client.delete_message_batch(
            QueueUrl=self.queue_url,
            Entries=[
                {"Id": str(index), "ReceiptHandle": message["ReceiptHandle"]}
                for index, message in enumerate(messages)
            ],
        )


@pytest.fixture
def delivery(aws_session: boto3.Session) -> Iterator[MotoDelivery]:
    with mock_aws():
        yield MotoDelivery.create(aws_session)


@pytest.fixture
def events_client(aws_session: boto3.Session) -> EventBridgeClient:
    return aws_session.client("events")


@pytest.fixture
def stubber(events_client: EventBridgeClient) -> Iterator[Stubber]:
    with Stubber(events_client) as active_stubber:
        yield active_stubber


@pytest.fixture
def sink(events_client: EventBridgeClient) -> EventBridgeSink:
    return EventBridgeSink(events_client, BUS_NAME)


class TestEventBridgeSink(EventSinkContract):
    delivery: MotoDelivery

    @pytest.fixture(autouse=True)
    def bind_delivery(self, delivery: MotoDelivery) -> None:
        self.delivery = delivery

    @pytest.fixture
    def event_sink(self) -> EventSink:
        return EventBridgeSink(self.delivery.events_client, BUS_NAME)

    def delivered_ids(self, event_sink: EventSink) -> list[str]:
        return ids_of(event.envelope for event in self.delivery.delivered_events())


class TestEventBridgeSinkDelivery:
    @pytest.mark.parametrize(
        "envelope",
        [
            pytest.param(stray_object_envelope(1), id="layout-violation"),
            pytest.param(rejected_object_envelope(), id="object-rejected"),
        ],
    )
    def test_delivers_the_envelope_as_a_crawlio_event_of_its_own_type(
        self, delivery: MotoDelivery, envelope: Envelope
    ) -> None:
        sink = EventBridgeSink(delivery.events_client, BUS_NAME)

        sink.publish([envelope])

        expected = DeliveredEvent(EVENT_SOURCE, envelope.type.value, envelope)
        assert delivery.delivered_events() == [expected]

    def test_reports_every_id_failed_when_the_bus_does_not_exist(
        self, delivery: MotoDelivery
    ) -> None:
        sink = EventBridgeSink(delivery.events_client, MISSING_BUS_NAME)
        batch = stray_object_envelopes(3)

        result = sink.publish(batch)

        assert result.failed_ids == frozenset(ids_of(batch))
        assert delivery.delivered_events() == []


class TestEventBridgeSinkNaming:
    def test_is_named_eventbridge_by_default(
        self, events_client: EventBridgeClient
    ) -> None:
        assert EventBridgeSink(events_client, BUS_NAME).name == "eventbridge"

    def test_is_named_as_requested(self, events_client: EventBridgeClient) -> None:
        assert EventBridgeSink(events_client, BUS_NAME, name="audit").name == "audit"


class TestEventBridgeSinkRequests:
    @pytest.mark.parametrize(
        "envelope",
        [
            pytest.param(stray_object_envelope(1), id="layout-violation"),
            pytest.param(rejected_object_envelope(), id="object-rejected"),
        ],
    )
    def test_sends_the_envelope_as_a_compact_crawlio_event_on_the_bus(
        self, sink: EventBridgeSink, stubber: Stubber, envelope: Envelope
    ) -> None:
        stubber.add_response(
            "put_events", accepted_response(1), request_params([envelope])
        )

        result = sink.publish([envelope])

        assert result == PublishResult()
        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("detail_type", DOCUMENTED_EVENT_TYPES)
    def test_sends_the_envelope_type_as_the_detail_type(self, detail_type: str) -> None:
        envelope = envelope_of_type(EventType(detail_type))
        fake_client = FakeEventsClient()

        sink_over(fake_client).publish([envelope])

        ((entry,),) = fake_client.requests
        assert entry["DetailType"] == detail_type
        assert json.loads(entry["Detail"])["type"] == detail_type

    def test_sends_nothing_when_there_is_nothing_to_publish(self) -> None:
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish(())

        assert result == PublishResult()
        assert fake_client.requests == []

    @pytest.mark.parametrize(
        ("batch_size", "request_sizes"),
        [
            pytest.param(1, [1], id="one-envelope"),
            pytest.param(10, [10], id="exactly-one-request"),
            pytest.param(11, [10, 1], id="just-beyond-one-request"),
            pytest.param(20, [10, 10], id="exactly-two-requests"),
            pytest.param(25, [10, 10, 5], id="several-requests"),
        ],
    )
    def test_sends_at_most_ten_entries_per_request_in_publish_order(
        self,
        sink: EventBridgeSink,
        stubber: Stubber,
        batch_size: int,
        request_sizes: list[int],
    ) -> None:
        batch = stray_object_envelopes(batch_size)
        stub_accepted_requests(stubber, consecutive_groups(batch, request_sizes))

        result = sink.publish(batch)

        assert result == PublishResult()
        stubber.assert_no_pending_responses()


class TestEventBridgeSinkRequestSize:
    @pytest.mark.parametrize(
        "entry_bytes",
        [
            pytest.param(
                PREVIOUS_REQUEST_CAP_BYTES + 1, id="one-byte-above-the-previous-cap"
            ),
            pytest.param(MID_SIZE_ENVELOPE_BYTES, id="about-300-kibibytes"),
            pytest.param(MAX_REQUEST_BYTES - 1, id="one-byte-below-the-limit"),
        ],
    )
    def test_sends_an_envelope_above_the_previous_cap_in_a_single_request(
        self, entry_bytes: int
    ) -> None:
        envelope = envelope_of_size(entry_bytes)
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish([envelope])

        assert result == PublishResult()
        assert fake_client.requests == [entries_of([envelope])]

    def test_packs_envelopes_above_the_previous_cap_together_up_to_the_size_limit(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        batch = [
            envelope_of_size(MID_SIZE_ENVELOPE_BYTES, number) for number in range(4)
        ]
        stub_accepted_requests(stubber, consecutive_groups(batch, [3, 1]))

        result = sink.publish(batch)

        assert result == PublishResult()
        stubber.assert_no_pending_responses()

    def test_starts_a_new_request_when_the_next_entry_would_exceed_the_size_limit(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        batch = [envelope_of_size(LARGE_ENVELOPE_BYTES, number) for number in range(5)]
        stub_accepted_requests(stubber, consecutive_groups(batch, [2, 2, 1]))

        result = sink.publish(batch)

        assert result == PublishResult()
        stubber.assert_no_pending_responses()

    def test_keeps_publish_order_instead_of_back_filling_earlier_requests(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        batch = [
            envelope_of_size(600 * KIBIBYTE, 0),
            envelope_of_size(600 * KIBIBYTE, 1),
            envelope_of_size(200 * KIBIBYTE, 2),
        ]
        stub_accepted_requests(stubber, consecutive_groups(batch, [1, 2]))

        result = sink.publish(batch)

        assert result == PublishResult()
        stubber.assert_no_pending_responses()

    def test_keeps_entries_in_one_request_when_they_total_one_byte_below_the_size_limit(
        self,
    ) -> None:
        batch = [
            envelope_of_size(HALF_REQUEST_BYTES, 0),
            envelope_of_size(HALF_REQUEST_BYTES - 1, 1),
        ]
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish(batch)

        assert result == PublishResult()
        assert fake_client.requests == [entries_of(batch)]

    def test_splits_before_the_entry_that_brings_the_request_to_exactly_the_size_limit(
        self,
    ) -> None:
        first, second = [
            envelope_of_size(HALF_REQUEST_BYTES, number) for number in range(2)
        ]
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish([first, second])

        assert result == PublishResult()
        assert fake_client.requests == [entries_of([first]), entries_of([second])]

    def test_splits_before_the_entry_that_goes_one_byte_over_the_size_limit(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        batch = [
            envelope_of_size(HALF_REQUEST_BYTES, 0),
            envelope_of_size(HALF_REQUEST_BYTES + 1, 1),
        ]
        stub_accepted_requests(stubber, consecutive_groups(batch, [1, 1]))

        result = sink.publish(batch)

        assert result == PublishResult()
        stubber.assert_no_pending_responses()

    def test_reports_an_entry_of_exactly_the_size_limit_failed_without_sending_it(
        self,
    ) -> None:
        at_the_limit = envelope_of_size(MAX_REQUEST_BYTES, 0)
        small = envelope_of_size(SMALL_ENVELOPE_BYTES, 1)
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish([at_the_limit, small])

        assert result.failed_ids == frozenset({at_the_limit.id})
        assert fake_client.requests == [entries_of([small])]

    def test_reports_an_oversize_envelope_failed_without_sending_it(self) -> None:
        oversize = envelope_of_size(MAX_REQUEST_BYTES + 1)
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish([oversize])

        assert result.failed_ids == frozenset({oversize.id})
        assert fake_client.requests == []

    def test_still_sends_the_neighbours_of_an_oversize_envelope(self) -> None:
        before = envelope_of_size(SMALL_ENVELOPE_BYTES, 0)
        oversize = envelope_of_size(MAX_REQUEST_BYTES + 1, 1)
        after = envelope_of_size(SMALL_ENVELOPE_BYTES, 2)
        fake_client = FakeEventsClient()

        result = sink_over(fake_client).publish([before, oversize, after])

        assert result.failed_ids == frozenset({oversize.id})
        assert fake_client.requests == [entries_of([before, after])]

    def test_logs_a_warning_naming_the_oversize_envelope(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger=SINK_LOGGER_NAME)
        oversize = envelope_of_size(MAX_REQUEST_BYTES + 1)

        sink_over(FakeEventsClient()).publish([oversize])

        warnings = sink_warnings(caplog)
        assert len(warnings) == 1
        assert oversize.id in logged_values(warnings[0])

    @pytest.mark.parametrize(
        "entry_bytes",
        [
            pytest.param(MAX_REQUEST_BYTES, id="exactly-the-limit"),
            pytest.param(MAX_REQUEST_BYTES + 1, id="one-byte-above-the-limit"),
        ],
    )
    def test_logs_the_event_id_and_size_of_the_oversize_envelope_as_extra_fields(
        self, caplog: pytest.LogCaptureFixture, entry_bytes: int
    ) -> None:
        caplog.set_level(logging.WARNING, logger=SINK_LOGGER_NAME)
        oversize = envelope_of_size(entry_bytes)

        sink_over(FakeEventsClient()).publish([oversize])

        (warning,) = sink_warnings(caplog)
        extra_values = {str(value) for value in extra_fields(warning).values()}
        assert {oversize.id, str(entry_size(oversize))} <= extra_values


class TestEventBridgeSinkAtLeastOnceDelivery:
    def test_sends_identical_detail_with_the_same_envelope_id_when_published_twice(
        self,
    ) -> None:
        envelope = stray_object_envelope(1)
        fake_client = FakeEventsClient()
        sink = sink_over(fake_client)

        sink.publish([envelope])
        sink.publish([envelope])

        ((first,), (second,)) = fake_client.requests
        assert second == first
        assert json.loads(first["Detail"])["id"] == envelope.id
        assert json.loads(second["Detail"])["id"] == envelope.id

    @pytest.mark.parametrize(("error_code", "http_status"), WHOLE_CALL_ERROR_PARAMETERS)
    def test_resends_the_ids_of_a_request_that_failed_as_a_whole_with_the_same_id(
        self,
        sink: EventBridgeSink,
        stubber: Stubber,
        error_code: str,
        http_status: int,
    ) -> None:
        batch = stray_object_envelopes(BATCH_BEYOND_ONE_REQUEST)
        first, second, third = consecutive_groups(batch, [10, 10, 5])
        stub_accepted_requests(stubber, [first])
        stubber.add_client_error(
            "put_events",
            service_error_code=error_code,
            http_status_code=http_status,
            expected_params=request_params(second),
        )
        stub_accepted_requests(stubber, [third])
        failed_ids = sink.publish(batch).failed_ids
        retry = [envelope for envelope in batch if envelope.id in failed_ids]
        stub_accepted_requests(stubber, [retry])

        retried = sink.publish(retry)

        assert ids_of(retry) == ids_of(second)
        assert retried == PublishResult()
        stubber.assert_no_pending_responses()


class TestEventBridgeSinkFailureReporting:
    def test_reports_the_entries_eventbridge_rejected_as_failed(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        batch = stray_object_envelopes(len(REJECTED_ENTRY_ERROR_CODES))
        stubber.add_response(
            "put_events",
            put_events_response(REJECTED_ENTRY_ERROR_CODES),
            request_params(batch),
        )

        result = sink.publish(batch)

        assert result.failed_ids == frozenset({batch[1].id, batch[3].id})
        assert not result.all_accepted

    def test_matches_a_rejected_entry_of_a_later_request_to_its_own_envelope(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        batch = stray_object_envelopes(12)
        first_request, second_request = consecutive_groups(batch, [10, 2])
        stub_accepted_requests(stubber, [first_request])
        stubber.add_response(
            "put_events",
            put_events_response([None, "InternalFailure"]),
            request_params(second_request),
        )

        result = sink.publish(batch)

        assert result.failed_ids == frozenset({batch[11].id})

    def test_matches_rejected_entries_to_their_own_envelopes_around_an_oversize_one(
        self, sink: EventBridgeSink, stubber: Stubber
    ) -> None:
        before = envelope_of_size(SMALL_ENVELOPE_BYTES, 0)
        oversize = envelope_of_size(MAX_REQUEST_BYTES + 1, 1)
        after = envelope_of_size(SMALL_ENVELOPE_BYTES, 2)
        stubber.add_response(
            "put_events",
            put_events_response([None, "InternalFailure"]),
            request_params([before, after]),
        )

        result = sink.publish([before, oversize, after])

        assert result.failed_ids == frozenset({oversize.id, after.id})

    @pytest.mark.parametrize(("error_code", "http_status"), WHOLE_CALL_ERROR_PARAMETERS)
    def test_reports_every_id_of_a_request_that_failed_as_a_whole_and_carries_on(
        self,
        sink: EventBridgeSink,
        stubber: Stubber,
        error_code: str,
        http_status: int,
    ) -> None:
        batch = stray_object_envelopes(BATCH_BEYOND_ONE_REQUEST)
        first, second, third = consecutive_groups(batch, [10, 10, 5])
        stub_accepted_requests(stubber, [first])
        stubber.add_client_error(
            "put_events",
            service_error_code=error_code,
            http_status_code=http_status,
            expected_params=request_params(second),
        )
        stub_accepted_requests(stubber, [third])

        result = sink.publish(batch)

        assert result.failed_ids == frozenset(ids_of(second))
        stubber.assert_no_pending_responses()

    def test_logs_a_warning_when_a_request_failed_as_a_whole(
        self,
        sink: EventBridgeSink,
        stubber: Stubber,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.WARNING, logger=SINK_LOGGER_NAME)
        batch = stray_object_envelopes(2)
        stubber.add_client_error(
            "put_events",
            service_error_code="ThrottlingException",
            http_status_code=400,
            expected_params=request_params(batch),
        )

        sink.publish(batch)

        assert sink_warnings(caplog)

    @pytest.mark.parametrize("error", UNREACHABLE_ERRORS)
    def test_reports_every_id_of_a_request_that_could_not_be_made_and_carries_on(
        self, error: BotoCoreError
    ) -> None:
        batch = stray_object_envelopes(BATCH_BEYOND_ONE_REQUEST)
        groups = consecutive_groups(batch, [10, 10, 5])
        fake_client = FakeEventsClient(failures={1: error})

        result = sink_over(fake_client).publish(batch)

        assert result.failed_ids == frozenset(ids_of(groups[1]))
        assert fake_client.requests == [entries_of(group) for group in groups]

    def test_logs_a_warning_when_a_request_could_not_be_made(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger=SINK_LOGGER_NAME)
        fake_client = FakeEventsClient(
            {0: EndpointConnectionError(endpoint_url=ENDPOINT_URL)}
        )

        sink_over(fake_client).publish(stray_object_envelopes(2))

        assert sink_warnings(caplog)


class TestEventBridgeSinkIncompleteResponses:
    @pytest.mark.parametrize(
        ("answered_codes", "failed_positions"), SHORT_RESPONSE_PARAMETERS
    )
    def test_reports_the_rejected_and_the_unanswered_envelopes_failed(
        self,
        sink: EventBridgeSink,
        stubber: Stubber,
        answered_codes: list[str | None],
        failed_positions: set[int],
    ) -> None:
        batch = stray_object_envelopes(EVENTBRIDGE_REQUEST_SIZE)
        stubber.add_response(
            "put_events", put_events_response(answered_codes), request_params(batch)
        )

        result = sink.publish(batch)

        expected = {batch[position].id for position in failed_positions}
        assert result.failed_ids == frozenset(expected)

    @pytest.mark.parametrize(
        "failed_entry_count",
        [
            pytest.param(3, id="counts-every-entry-failed"),
            pytest.param(0, id="counts-no-entry-failed"),
        ],
    )
    def test_reports_every_envelope_failed_when_the_response_has_no_entries(
        self, sink: EventBridgeSink, stubber: Stubber, failed_entry_count: int
    ) -> None:
        batch = stray_object_envelopes(3)
        stubber.add_response(
            "put_events",
            response_without_entries(failed_entry_count),
            request_params(batch),
        )

        result = sink.publish(batch)

        assert result.failed_ids == frozenset(ids_of(batch))

    @pytest.mark.parametrize("short_request_index", [0, 1, 2])
    def test_fails_only_the_unanswered_envelopes_of_the_short_request_and_carries_on(
        self, sink: EventBridgeSink, stubber: Stubber, short_request_index: int
    ) -> None:
        batch = stray_object_envelopes(BATCH_BEYOND_ONE_REQUEST)
        groups = consecutive_groups(batch, [10, 10, 5])
        for index, group in enumerate(groups):
            response = (
                put_events_response([None, "InternalFailure"])
                if index == short_request_index
                else accepted_response(len(group))
            )
            stubber.add_response("put_events", response, request_params(group))

        result = sink.publish(batch)

        assert result.failed_ids == frozenset(ids_of(groups[short_request_index][1:]))
        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(
        ("answered_codes", "failed_positions"), EXTRA_ENTRY_PARAMETERS
    )
    def test_ignores_response_entries_beyond_the_envelopes_it_sent(
        self,
        sink: EventBridgeSink,
        stubber: Stubber,
        answered_codes: list[str | None],
        failed_positions: set[int],
    ) -> None:
        batch = stray_object_envelopes(2)
        stubber.add_response(
            "put_events", put_events_response(answered_codes), request_params(batch)
        )

        result = sink.publish(batch)

        expected = {batch[position].id for position in failed_positions}
        assert result.failed_ids == frozenset(expected)
