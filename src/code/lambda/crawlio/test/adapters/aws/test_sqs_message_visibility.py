import json
import logging
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

import boto3
import pytest
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.compat import HTTPHeaders
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from botocore.stub import Stubber
from crawlio.adapters.aws.sqs_message_visibility import SqsMessageVisibility
from crawlio.ports.errors import TransientError
from crawlio.ports.message_visibility import (
    MessageHandle,
    MessageVisibility,
    MessageVisibilityError,
)
from moto import mock_aws
from mypy_boto3_sqs import SQSClient
from mypy_boto3_sqs.type_defs import (
    ChangeMessageVisibilityBatchRequestEntryTypeDef,
    MessageTypeDef,
)

from ...contracts.message_visibility_contract import (
    FIVE_MINUTES,
    NO_DELAY,
    MessageVisibilityContract,
    delays_for,
)

QUEUE_NAME = "example-work-queue"
QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/example-work-queue"
ENDPOINT_URL = "https://sqs.us-east-1.amazonaws.com"
BATCH_OPERATION = "change_message_visibility_batch"
BATCH_OPERATION_NAME = "sqs.ChangeMessageVisibilityBatch"
IN_FLIGHT_COUNT = 12
RECEIVE_LIMIT = 10
FIVE_MINUTES_IN_SECONDS = 300
TWELVE_HOURS_IN_SECONDS = 43200
STALE_RECEIPT_HANDLE_CODE = "ReceiptHandleIsInvalid"
STALE_RECEIPT_HANDLE_MESSAGE = "The input receipt handle is invalid."
INVALID_TIMEOUT_CODE = "InvalidParameterValue"
TOTAL_TIMEOUT_MESSAGE = (
    "Value 43200 for parameter VisibilityTimeout is invalid. Reason: Total "
    "VisibilityTimeout for the message is beyond the limit [43200 seconds]"
)
JSON_CONTENT_TYPE = "application/x-amz-json-1.0"
MOTO_TOTAL_TIMEOUT_REASON = (
    "moto rejects a 43200 second timeout after delivery as a whole-request "
    "InvalidParameterValue, and real SQS can also reject it because it caps "
    "total visibility at 12 hours from receipt; the Stubber tests cover that "
    "rejected outcome"
)
ONE_MICROSECOND = timedelta(microseconds=1)
ONE_SECOND = timedelta(seconds=1)
TWELVE_HOURS = timedelta(hours=12)
DELAYS_AND_THEIR_TIMEOUTS = [
    pytest.param(NO_DELAY, 0, id="zero"),
    pytest.param(ONE_MICROSECOND, 1, id="sub-second-rounds-up"),
    pytest.param(timedelta(milliseconds=1200), 2, id="one-point-two-seconds"),
    pytest.param(ONE_SECOND - ONE_MICROSECOND, 1, id="just-below-a-second"),
    pytest.param(ONE_SECOND, 1, id="exactly-a-second"),
    pytest.param(ONE_SECOND + ONE_MICROSECOND, 2, id="just-above-a-second"),
    pytest.param(timedelta(seconds=7), 7, id="whole-seconds-stay-whole"),
    pytest.param(FIVE_MINUTES, FIVE_MINUTES_IN_SECONDS, id="five-minutes"),
    pytest.param(
        TWELVE_HOURS - ONE_MICROSECOND, TWELVE_HOURS_IN_SECONDS, id="just-below-12h"
    ),
    pytest.param(TWELVE_HOURS, TWELVE_HOURS_IN_SECONDS, id="exactly-12h"),
    pytest.param(
        TWELVE_HOURS + ONE_MICROSECOND, TWELVE_HOURS_IN_SECONDS, id="just-above-12h"
    ),
    pytest.param(timedelta(hours=13), TWELVE_HOURS_IN_SECONDS, id="13h"),
    pytest.param(timedelta(days=3), TWELVE_HOURS_IN_SECONDS, id="several-days"),
    pytest.param(timedelta.max, TWELVE_HOURS_IN_SECONDS, id="largest-delay"),
]
CHUNK_SIZES_FOR_HANDLE_COUNT = [
    pytest.param(1, [1], id="one"),
    pytest.param(10, [10], id="exactly-one-request"),
    pytest.param(11, [10, 1], id="one-over"),
    pytest.param(12, [10, 2], id="twelve"),
    pytest.param(20, [10, 10], id="exactly-two-requests"),
    pytest.param(25, [10, 10, 5], id="twenty-five"),
]
NEGATIVE_DELAYS = [
    pytest.param(-ONE_MICROSECOND, id="one-microsecond-early"),
    pytest.param(-ONE_SECOND, id="one-second-early"),
    pytest.param(-timedelta(hours=13), id="far-early"),
]
WHOLE_CALL_ERROR_PARAMETERS = [
    pytest.param("RequestThrottled", 400, id="throttled"),
    pytest.param("InternalError", 500, id="internal-error"),
    pytest.param("InvalidParameterValue", 400, id="invalid-timeout"),
]
UNSENT_REQUEST_FAILURES = [
    pytest.param(EndpointConnectionError(endpoint_url=ENDPOINT_URL), id="unreachable"),
    pytest.param(ReadTimeoutError(endpoint_url=ENDPOINT_URL), id="timed-out"),
    pytest.param(TransientError("deadline", BATCH_OPERATION_NAME), id="deadline-guard"),
]


def throttled_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "RequestThrottled", "Message": "Rate exceeded"}},
        BATCH_OPERATION_NAME,
    )


def failed_entry(
    position: int,
    code: str = STALE_RECEIPT_HANDLE_CODE,
    message: str = STALE_RECEIPT_HANDLE_MESSAGE,
) -> dict[str, object]:
    return {
        "Id": str(position),
        "SenderFault": True,
        "Code": code,
        "Message": message,
    }


def successful_entries(count: int) -> list[dict[str, str]]:
    return [{"Id": str(position)} for position in range(count)]


LOGGED_FAILURES = [
    pytest.param(throttled_error(), "RequestThrottled", id="client-error"),
    pytest.param(ClientError({}, BATCH_OPERATION_NAME), "Unknown", id="no-code"),
    pytest.param(
        EndpointConnectionError(endpoint_url=ENDPOINT_URL),
        "EndpointConnectionError",
        id="unreachable",
    ),
    pytest.param(
        ReadTimeoutError(endpoint_url=ENDPOINT_URL), "ReadTimeoutError", id="timed-out"
    ),
    pytest.param(
        TransientError("deadline", BATCH_OPERATION_NAME),
        BATCH_OPERATION_NAME,
        id="deadline-guard",
    ),
]
CONFIRMED_IDS_AND_UNCONFIRMED_POSITIONS = [
    pytest.param([], {0, 1, 2}, id="nothing-listed"),
    pytest.param(["0"], {1, 2}, id="only-the-first-listed"),
    pytest.param(["0", "2"], {1}, id="the-middle-one-unlisted"),
    pytest.param(["0", "1", "2"], set(), id="all-listed"),
    pytest.param(["0", "7"], {1, 2}, id="an-id-that-was-never-sent"),
]
OMITTED_LIST_BODIES_AND_UNCONFIRMED_POSITIONS = [
    pytest.param({"Failed": [failed_entry(1)]}, {0, 1, 2}, id="no-successful-list"),
    pytest.param(
        {"Failed": [failed_entry(0), failed_entry(1), failed_entry(2)]},
        {0, 1, 2},
        id="no-successful-list-and-all-failed",
    ),
    pytest.param({}, {0, 1, 2}, id="neither-list"),
    pytest.param({"Successful": successful_entries(3)[::2]}, {1}, id="no-failed-list"),
]
SHARED_RECEIPT_HANDLE = "shared-receipt-handle"
LOGGER_NAME = "crawlio.adapters.aws.sqs_message_visibility"
STANDARD_RECORD_FIELDS = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}


def handles_of(count: int) -> list[MessageHandle]:
    return [
        MessageHandle(f"receipt-handle-{number}", number % 3 + 1)
        for number in range(count)
    ]


def consecutive_chunks(
    handles: Sequence[MessageHandle], chunk_sizes: Sequence[int]
) -> list[Sequence[MessageHandle]]:
    chunks: list[Sequence[MessageHandle]] = []
    start = 0
    for chunk_size in chunk_sizes:
        chunks.append(handles[start : start + chunk_size])
        start += chunk_size

    return chunks


def entries_with_timeouts(
    handles: Sequence[MessageHandle], timeouts: Sequence[int]
) -> list[ChangeMessageVisibilityBatchRequestEntryTypeDef]:
    return [
        {
            "Id": str(position),
            "ReceiptHandle": handle.receipt_handle,
            "VisibilityTimeout": timeout,
        }
        for position, (handle, timeout) in enumerate(
            zip(handles, timeouts, strict=True)
        )
    ]


def entries_for(
    handles: Sequence[MessageHandle], timeout: int = FIVE_MINUTES_IN_SECONDS
) -> list[ChangeMessageVisibilityBatchRequestEntryTypeDef]:
    return entries_with_timeouts(handles, [timeout] * len(handles))


def request_params(
    handles: Sequence[MessageHandle], timeout: int = FIVE_MINUTES_IN_SECONDS
) -> dict[str, object]:
    return {"QueueUrl": QUEUE_URL, "Entries": entries_for(handles, timeout)}


def request_params_with_timeouts(
    handles: Sequence[MessageHandle], timeouts: Sequence[int]
) -> dict[str, object]:
    return {"QueueUrl": QUEUE_URL, "Entries": entries_with_timeouts(handles, timeouts)}


def response_confirming(confirmed_ids: Sequence[str]) -> dict[str, object]:
    return {
        "Successful": [{"Id": entry_id} for entry_id in confirmed_ids],
        "Failed": [],
    }


def adapter_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == LOGGER_NAME and record.levelno == logging.WARNING
    ]


def extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        name: value
        for name, value in vars(record).items()
        if name not in STANDARD_RECORD_FIELDS
    }


def logged_values(record: logging.LogRecord) -> str:
    return " ".join(str(value) for value in vars(record).values())


def batch_response(
    entry_count: int,
    failed_positions: Collection[int] = (),
    failed_code: str = STALE_RECEIPT_HANDLE_CODE,
    failed_message: str = STALE_RECEIPT_HANDLE_MESSAGE,
) -> dict[str, object]:
    return {
        "Successful": [
            {"Id": str(position)}
            for position in range(entry_count)
            if position not in failed_positions
        ],
        "Failed": [
            failed_entry(position, failed_code, failed_message)
            for position in sorted(failed_positions)
        ],
    }


def handle_of(message: MessageTypeDef) -> MessageHandle:
    receive_count = int(message["Attributes"]["ApproximateReceiveCount"])

    return MessageHandle(message["ReceiptHandle"], receive_count)


class FakeSqsClient:
    def __init__(self, failures: Mapping[int, Exception] | None = None) -> None:
        self.requests: list[list[ChangeMessageVisibilityBatchRequestEntryTypeDef]] = []
        self._failures = failures or {}

    def change_message_visibility_batch(
        self,
        *,
        QueueUrl: str,
        Entries: Sequence[ChangeMessageVisibilityBatchRequestEntryTypeDef],
    ) -> dict[str, object]:
        request_number = len(self.requests)
        self.requests.append(list(Entries))
        if request_number in self._failures:
            raise self._failures[request_number]

        return batch_response(len(Entries))


def visibility_over(fake_client: FakeSqsClient) -> SqsMessageVisibility:
    return SqsMessageVisibility(cast("SQSClient", fake_client), QUEUE_URL)


class RawBody:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def stream(self) -> Iterator[bytes]:
        yield self._content


class WireResponses:
    def __init__(self, client: SQSClient, *bodies: Mapping[str, object]) -> None:
        self.request_count = 0
        self._bodies = iter(bodies)
        client.meta.events.register(
            f"before-send.{BATCH_OPERATION_NAME}",
            cast("Callable[..., None]", self._answer),
        )

    def _answer(self, request: AWSPreparedRequest, **_kwargs: object) -> AWSResponse:
        self.request_count += 1
        content = json.dumps(next(self._bodies)).encode()
        headers = HTTPHeaders()
        headers["content-type"] = JSON_CONTENT_TYPE

        return AWSResponse(str(request.url), 200, headers, RawBody(content))


@dataclass(frozen=True, slots=True)
class MotoQueue:
    client: SQSClient
    url: str

    @classmethod
    def create(cls, session: boto3.Session) -> MotoQueue:
        client = session.client("sqs")

        return cls(client, client.create_queue(QueueName=QUEUE_NAME)["QueueUrl"])

    def deliver_in_flight(self, count: int) -> list[MessageHandle]:
        for number in range(count):
            self.client.send_message(QueueUrl=self.url, MessageBody=f"message-{number}")
        handles: list[MessageHandle] = []
        while len(handles) < count:
            handles.extend(self._receive(count - len(handles)))

        return handles

    def deliver_stale(self) -> MessageHandle:
        [handle] = self.deliver_in_flight(1)
        self.client.delete_message(
            QueueUrl=self.url, ReceiptHandle=handle.receipt_handle
        )

        return handle

    def visible_message_count(self) -> int:
        attributes = self.client.get_queue_attributes(
            QueueUrl=self.url, AttributeNames=["ApproximateNumberOfMessages"]
        )["Attributes"]

        return int(attributes["ApproximateNumberOfMessages"])

    def _receive(self, limit: int) -> list[MessageHandle]:
        response = self.client.receive_message(
            QueueUrl=self.url,
            MaxNumberOfMessages=min(limit, RECEIVE_LIMIT),
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )

        return [handle_of(message) for message in response["Messages"]]


@pytest.fixture
def moto_queue(aws_session: boto3.Session) -> Iterator[MotoQueue]:
    with mock_aws():
        yield MotoQueue.create(aws_session)


@pytest.fixture
def stub_client(aws_session: boto3.Session) -> SQSClient:
    return aws_session.client("sqs")


@pytest.fixture
def stubber(stub_client: SQSClient) -> Iterator[Stubber]:
    with Stubber(stub_client) as active_stubber:
        yield active_stubber


@pytest.fixture
def stubbed_visibility(stub_client: SQSClient) -> SqsMessageVisibility:
    return SqsMessageVisibility(stub_client, QUEUE_URL)


class TestSqsMessageVisibility(MessageVisibilityContract):
    @pytest.fixture
    def visibility(self, moto_queue: MotoQueue) -> MessageVisibility:
        return SqsMessageVisibility(moto_queue.client, moto_queue.url)

    @pytest.fixture
    def in_flight_handles(self, moto_queue: MotoQueue) -> list[MessageHandle]:
        return moto_queue.deliver_in_flight(IN_FLIGHT_COUNT)

    @pytest.fixture
    def stale_handle(self, moto_queue: MotoQueue) -> MessageHandle:
        return moto_queue.deliver_stale()

    @pytest.mark.skip(reason=MOTO_TOTAL_TIMEOUT_REASON)
    def test_a_delay_beyond_the_maximum_is_accepted(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        super().test_a_delay_beyond_the_maximum_is_accepted(
            visibility, in_flight_handles
        )


class TestSqsMessageVisibilityEffects:
    def test_a_zero_delay_makes_every_in_flight_message_visible_again(
        self, moto_queue: MotoQueue
    ) -> None:
        in_flight_handles = moto_queue.deliver_in_flight(IN_FLIGHT_COUNT)
        visibility = SqsMessageVisibility(moto_queue.client, moto_queue.url)
        assert moto_queue.visible_message_count() == 0

        visibility.postpone(delays_for(in_flight_handles, NO_DELAY))

        assert moto_queue.visible_message_count() == IN_FLIGHT_COUNT

    def test_a_stale_handle_does_not_stop_the_other_handles_being_postponed(
        self, moto_queue: MotoQueue
    ) -> None:
        stale_handle = moto_queue.deliver_stale()
        in_flight_handles = moto_queue.deliver_in_flight(IN_FLIGHT_COUNT)
        visibility = SqsMessageVisibility(moto_queue.client, moto_queue.url)

        unpostponed = visibility.postpone(
            delays_for([stale_handle, *in_flight_handles], NO_DELAY)
        )

        assert unpostponed == frozenset({stale_handle})
        assert moto_queue.visible_message_count() == IN_FLIGHT_COUNT


class TestSqsMessageVisibilityRequests:
    def test_sends_the_queue_url_and_an_entry_per_handle_with_its_position_as_id(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        handles = handles_of(3)
        stubber.add_response(
            BATCH_OPERATION, batch_response(3), request_params(handles)
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset()
        stubber.assert_no_pending_responses()

    def test_sends_each_handle_with_its_own_timeout_in_request_order(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        first, second, third = handles_of(3)
        delays = {first: timedelta(seconds=30), second: NO_DELAY, third: FIVE_MINUTES}
        expected = {
            "QueueUrl": QUEUE_URL,
            "Entries": entries_with_timeouts([first, second, third], [30, 0, 300]),
        }
        stubber.add_response(BATCH_OPERATION, batch_response(3), expected)

        stubbed_visibility.postpone(delays)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(
        ("handle_count", "chunk_sizes"), CHUNK_SIZES_FOR_HANDLE_COUNT
    )
    def test_sends_requests_of_at_most_ten_entries_numbering_each_from_zero(
        self,
        stubbed_visibility: SqsMessageVisibility,
        stubber: Stubber,
        handle_count: int,
        chunk_sizes: Sequence[int],
    ) -> None:
        handles = handles_of(handle_count)
        for chunk in consecutive_chunks(handles, chunk_sizes):
            stubber.add_response(
                BATCH_OPERATION, batch_response(len(chunk)), request_params(chunk)
            )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset()
        stubber.assert_no_pending_responses()

    def test_sends_whole_second_timeouts_as_integers(self) -> None:
        fake_client = FakeSqsClient()
        delays = delays_for(handles_of(3), timedelta(milliseconds=1500))

        visibility_over(fake_client).postpone(delays)

        timeouts = [entry["VisibilityTimeout"] for entry in fake_client.requests[0]]
        assert timeouts == [2, 2, 2]
        assert all(type(timeout) is int for timeout in timeouts)


class TestSqsMessageVisibilityTimeouts:
    @pytest.mark.parametrize(("delay", "timeout"), DELAYS_AND_THEIR_TIMEOUTS)
    def test_asks_for_the_delay_rounded_up_to_whole_seconds_and_at_most_12_hours(
        self,
        stubbed_visibility: SqsMessageVisibility,
        stubber: Stubber,
        delay: timedelta,
        timeout: int,
    ) -> None:
        handles = handles_of(2)
        stubber.add_response(
            BATCH_OPERATION, batch_response(2), request_params(handles, timeout)
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles, delay))

        assert unpostponed == frozenset()
        stubber.assert_no_pending_responses()


class TestSqsMessageVisibilityResults:
    def test_reports_only_the_handles_whose_entries_failed(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        handles = handles_of(5)
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(5, failed_positions={1, 3}),
            request_params(handles),
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset({handles[1], handles[3]})
        assert isinstance(unpostponed, frozenset)
        stubber.assert_no_pending_responses()

    def test_resolves_a_failed_entry_id_within_its_own_request(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        first, second = consecutive_chunks(handles, [10, 2])
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(10, failed_positions={0}),
            request_params(first),
        )
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(2, failed_positions={1}),
            request_params(second),
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset({handles[0], handles[11]})
        stubber.assert_no_pending_responses()

    def test_reports_every_handle_when_every_entry_failed(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        handles = handles_of(4)
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(4, failed_positions={0, 1, 2, 3}),
            request_params(handles),
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset(handles)


class TestSqsMessageVisibilityFailures:
    @pytest.mark.parametrize(("error_code", "http_status"), WHOLE_CALL_ERROR_PARAMETERS)
    def test_leaves_a_request_that_failed_as_a_whole_unpostponed_and_carries_on(
        self,
        stubbed_visibility: SqsMessageVisibility,
        stubber: Stubber,
        error_code: str,
        http_status: int,
    ) -> None:
        handles = handles_of(25)
        first, second, third = consecutive_chunks(handles, [10, 10, 5])
        stubber.add_response(BATCH_OPERATION, batch_response(10), request_params(first))
        stubber.add_client_error(
            BATCH_OPERATION,
            service_error_code=error_code,
            http_status_code=http_status,
            expected_params=request_params(second),
        )
        stubber.add_response(BATCH_OPERATION, batch_response(5), request_params(third))

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset(second)
        stubber.assert_no_pending_responses()

    def test_combines_a_failed_request_with_failed_entries_of_a_later_request(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        first, second = consecutive_chunks(handles, [10, 2])
        stubber.add_client_error(
            BATCH_OPERATION,
            service_error_code="RequestThrottled",
            http_status_code=400,
            expected_params=request_params(first),
        )
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(2, failed_positions={0}),
            request_params(second),
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset({*first, second[0]})
        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("failure", UNSENT_REQUEST_FAILURES)
    @pytest.mark.parametrize("failing_request", [0, 1, 2])
    def test_leaves_a_request_that_could_not_be_made_unpostponed_and_carries_on(
        self, failure: Exception, failing_request: int
    ) -> None:
        handles = handles_of(25)
        chunks = consecutive_chunks(handles, [10, 10, 5])
        fake_client = FakeSqsClient(failures={failing_request: failure})

        unpostponed = visibility_over(fake_client).postpone(delays_for(handles))

        assert unpostponed == frozenset(chunks[failing_request])
        assert fake_client.requests == [entries_for(chunk) for chunk in chunks]

    @pytest.mark.parametrize("failure", UNSENT_REQUEST_FAILURES)
    def test_reports_every_handle_when_no_request_could_be_made(
        self, failure: Exception
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        fake_client = FakeSqsClient(failures={0: failure, 1: failure})

        unpostponed = visibility_over(fake_client).postpone(delays_for(handles))

        assert unpostponed == frozenset(handles)
        assert len(fake_client.requests) == 2


class TestSqsMessageVisibilityValidation:
    def test_sends_nothing_for_an_empty_mapping(self) -> None:
        fake_client = FakeSqsClient()

        unpostponed = visibility_over(fake_client).postpone({})

        assert unpostponed == frozenset()
        assert fake_client.requests == []

    @pytest.mark.parametrize("negative_delay", NEGATIVE_DELAYS)
    def test_sends_nothing_when_a_delay_in_a_later_request_is_negative(
        self, negative_delay: timedelta
    ) -> None:
        handles = handles_of(25)
        delays = delays_for(handles)
        delays[handles[-1]] = negative_delay
        fake_client = FakeSqsClient()

        with pytest.raises(MessageVisibilityError):
            visibility_over(fake_client).postpone(delays)

        assert fake_client.requests == []

    def test_sends_nothing_when_the_first_delay_is_negative(self) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        delays = delays_for(handles)
        delays[handles[0]] = -ONE_SECOND
        fake_client = FakeSqsClient()

        with pytest.raises(MessageVisibilityError):
            visibility_over(fake_client).postpone(delays)

        assert fake_client.requests == []


class TestSqsMessageVisibilityOrdering:
    def test_follows_the_mapping_order_and_each_delay_across_request_boundaries(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        ordered = list(reversed(handles_of(25)))
        timeouts = list(range(1, 26))
        delays = {
            handle: timedelta(seconds=timeout)
            for handle, timeout in zip(ordered, timeouts, strict=True)
        }
        for start in range(0, len(ordered), 10):
            requested = ordered[start : start + 10]
            stubber.add_response(
                BATCH_OPERATION,
                batch_response(len(requested)),
                request_params_with_timeouts(requested, timeouts[start : start + 10]),
            )

        unpostponed = stubbed_visibility.postpone(delays)

        assert unpostponed == frozenset()
        stubber.assert_no_pending_responses()

    def test_resolves_failures_either_side_of_a_request_boundary_in_mapping_order(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        ordered = list(reversed(handles_of(25)))
        first, second, third = consecutive_chunks(ordered, [10, 10, 5])
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(10, failed_positions={9}),
            request_params(first),
        )
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(10, failed_positions={0}),
            request_params(second),
        )
        stubber.add_response(BATCH_OPERATION, batch_response(5), request_params(third))

        unpostponed = stubbed_visibility.postpone(delays_for(ordered))

        assert unpostponed == frozenset({ordered[9], ordered[10]})
        stubber.assert_no_pending_responses()


class TestSqsMessageVisibilitySharedReceiptHandles:
    @pytest.mark.parametrize("failed_position", [0, 1])
    def test_reports_only_the_handle_whose_entry_failed(
        self,
        stubbed_visibility: SqsMessageVisibility,
        stubber: Stubber,
        failed_position: int,
    ) -> None:
        first = MessageHandle(SHARED_RECEIPT_HANDLE, 1)
        second = MessageHandle(SHARED_RECEIPT_HANDLE, 2)
        stubber.add_response(
            BATCH_OPERATION,
            batch_response(2, failed_positions={failed_position}),
            request_params_with_timeouts([first, second], [300, 30]),
        )

        unpostponed = stubbed_visibility.postpone(
            {first: FIVE_MINUTES, second: timedelta(seconds=30)}
        )

        assert unpostponed == frozenset({(first, second)[failed_position]})
        stubber.assert_no_pending_responses()


class TestSqsMessageVisibilityIncompleteResponses:
    @pytest.mark.parametrize(
        ("confirmed_ids", "unconfirmed_positions"),
        CONFIRMED_IDS_AND_UNCONFIRMED_POSITIONS,
    )
    def test_reports_every_handle_the_response_does_not_confirm(
        self,
        stubbed_visibility: SqsMessageVisibility,
        stubber: Stubber,
        confirmed_ids: Sequence[str],
        unconfirmed_positions: Collection[int],
    ) -> None:
        handles = handles_of(3)
        stubber.add_response(
            BATCH_OPERATION, response_confirming(confirmed_ids), request_params(handles)
        )

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset(
            handles[position] for position in unconfirmed_positions
        )
        stubber.assert_no_pending_responses()

    def test_carries_on_after_a_short_response_to_an_earlier_request(
        self, stubbed_visibility: SqsMessageVisibility, stubber: Stubber
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        first, second = consecutive_chunks(handles, [10, 2])
        stubber.add_response(
            BATCH_OPERATION, response_confirming([]), request_params(first)
        )
        stubber.add_response(BATCH_OPERATION, batch_response(2), request_params(second))

        unpostponed = stubbed_visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset(first)
        stubber.assert_no_pending_responses()


class TestSqsMessageVisibilityOmittedLists:
    @pytest.mark.parametrize(
        ("body", "unconfirmed_positions"),
        OMITTED_LIST_BODIES_AND_UNCONFIRMED_POSITIONS,
    )
    def test_reports_every_handle_the_wire_response_does_not_confirm(
        self,
        stub_client: SQSClient,
        body: Mapping[str, object],
        unconfirmed_positions: Collection[int],
    ) -> None:
        handles = handles_of(3)
        wire = WireResponses(stub_client, body)
        visibility = SqsMessageVisibility(stub_client, QUEUE_URL)

        unpostponed = visibility.postpone(delays_for(handles))

        expected = {handles[position] for position in unconfirmed_positions}
        assert unpostponed == frozenset(expected)
        assert wire.request_count == 1

    def test_carries_on_after_a_response_without_a_successful_list(
        self, stub_client: SQSClient
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        first, _second = consecutive_chunks(handles, [10, 2])
        wire = WireResponses(
            stub_client,
            {"Failed": [failed_entry(0)]},
            {"Successful": successful_entries(2)},
        )
        visibility = SqsMessageVisibility(stub_client, QUEUE_URL)

        unpostponed = visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset(first)
        assert wire.request_count == 2

    def test_confirms_earlier_requests_when_a_later_response_has_no_successful_list(
        self, stub_client: SQSClient
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        _first, second = consecutive_chunks(handles, [10, 2])
        wire = WireResponses(
            stub_client,
            {"Successful": successful_entries(10)},
            {"Failed": [failed_entry(0)]},
        )
        visibility = SqsMessageVisibility(stub_client, QUEUE_URL)

        unpostponed = visibility.postpone(delays_for(handles))

        assert unpostponed == frozenset(second)
        assert wire.request_count == 2


class TestSqsMessageVisibilityReceiptAge:
    @pytest.mark.parametrize("rejected_position", [3, 11])
    def test_reports_only_the_handle_whose_12_hour_timeout_was_rejected(
        self,
        stubbed_visibility: SqsMessageVisibility,
        stubber: Stubber,
        rejected_position: int,
    ) -> None:
        handles = handles_of(IN_FLIGHT_COUNT)
        rejected = handles[rejected_position]
        delays = delays_for(handles) | {rejected: timedelta(hours=13)}
        timeouts = [FIVE_MINUTES_IN_SECONDS] * IN_FLIGHT_COUNT
        timeouts[rejected_position] = TWELVE_HOURS_IN_SECONDS
        for start, requested in ((0, handles[:10]), (10, handles[10:])):
            failed_here = (
                {rejected_position - start} if rejected in requested else set()
            )
            stubber.add_response(
                BATCH_OPERATION,
                batch_response(
                    len(requested),
                    failed_here,
                    INVALID_TIMEOUT_CODE,
                    TOTAL_TIMEOUT_MESSAGE,
                ),
                request_params_with_timeouts(requested, timeouts[start : start + 10]),
            )

        unpostponed = stubbed_visibility.postpone(delays)

        assert unpostponed == frozenset({rejected})
        stubber.assert_no_pending_responses()


class TestSqsMessageVisibilityLogging:
    @pytest.fixture(autouse=True)
    def capture_warnings(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

    @pytest.mark.parametrize(("failure", "error_code"), LOGGED_FAILURES)
    def test_logs_the_error_code_entry_count_and_queue_of_a_failed_request(
        self, caplog: pytest.LogCaptureFixture, failure: Exception, error_code: str
    ) -> None:
        fake_client = FakeSqsClient(failures={1: failure})

        visibility_over(fake_client).postpone(delays_for(handles_of(IN_FLIGHT_COUNT)))

        [warning] = adapter_warnings(caplog)
        assert extra_fields(warning) == {
            "error_code": error_code,
            "entry_count": 2,
            "queue_url": QUEUE_URL,
        }

    def test_logs_one_warning_for_each_failed_request(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        failure = TransientError("deadline", BATCH_OPERATION_NAME)
        fake_client = FakeSqsClient(failures={0: failure, 2: failure})

        visibility_over(fake_client).postpone(delays_for(handles_of(25)))

        entry_counts = [
            extra_fields(warning)["entry_count"] for warning in adapter_warnings(caplog)
        ]
        assert entry_counts == [10, 5]

    def test_logs_nothing_when_every_request_succeeds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_client = FakeSqsClient()

        visibility_over(fake_client).postpone(delays_for(handles_of(25)))

        assert adapter_warnings(caplog) == []

    def test_does_not_log_receipt_handles(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        handles = handles_of(3)
        fake_client = FakeSqsClient(failures={0: throttled_error()})

        visibility_over(fake_client).postpone(delays_for(handles))

        logged = " ".join(
            logged_values(warning) for warning in adapter_warnings(caplog)
        )
        assert adapter_warnings(caplog)
        assert not any(handle.receipt_handle in logged for handle in handles)
