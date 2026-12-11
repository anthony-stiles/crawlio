from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from io import BytesIO
from typing import cast

import boto3
import pytest
from botocore import endpoint as botocore_endpoint
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.client import BaseClient
from botocore.compat import HTTPHeaders
from botocore.exceptions import EndpointConnectionError
from crawlio.adapters.aws.client_config import (
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    client_config,
)
from crawlio.adapters.aws.deadline_guard import (
    BATCH_RESPONSE_ALLOWANCE,
    INVOCATION_RESERVE,
    DeadlineGuard,
)
from crawlio.ports.errors import TransientError
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table
from mypy_boto3_events.type_defs import PutEventsRequestEntryTypeDef
from mypy_boto3_glue import GlueClient
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import PaginatorConfigTypeDef
from urllib3 import HTTPResponse

BUCKET = "example-bucket"
OBJECT_KEY = "inventory/report.csv"
OTHER_OBJECT_KEY = "inventory/summary.csv"
OBJECT_CONTENT = b"example-content"
DATABASE = "example_db"
ENDPOINT_URL = "https://glue.example.invalid"
TABLE_NAME = "example_table"
TABLE_KEY = "item_id"
FIRST_ITEM = {TABLE_KEY: "first"}
ONE_KEY_PAGES: PaginatorConfigTypeDef = {"PageSize": 1}
LOG_GROUP = "example-group"
LOG_STREAM = "example-stream"
LOG_EVENT = {"timestamp": 1, "message": "example-message"}
DEADLINE_OPERATION = "deadline"
NO_TIME = timedelta(0)
ONE_MICROSECOND = timedelta(microseconds=1)
ONE_SECOND = timedelta(seconds=1)
PLENTY_OF_TIME = timedelta(minutes=5)
SMALL_CUSTOM_RESERVE = timedelta(seconds=5)
LARGE_CUSTOM_RESERVE = timedelta(seconds=60)
THROTTLED_STATUS = 400
SUCCESS_STATUS = 200
JSON_CONTENT_TYPE = "application/x-amz-json-1.1"
THROTTLED_BODY = b'{"__type": "ThrottlingException", "message": "Rate exceeded"}'
DATABASE_BODY = b'{"Database": {"Name": "example_db"}}'
EVENT_ENTRY: PutEventsRequestEntryTypeDef = {
    "Source": "example.source",
    "DetailType": "example",
    "Detail": "{}",
}
TIME_LEFT_THAT_IS_SENT = [
    pytest.param(PLENTY_OF_TIME, id="plenty-of-time"),
    pytest.param(
        INVOCATION_RESERVE + ONE_MICROSECOND, id="one-microsecond-above-reserve"
    ),
    pytest.param(INVOCATION_RESERVE, id="exactly-the-reserve"),
]
TIME_LEFT_THAT_IS_BLOCKED = [
    pytest.param(
        INVOCATION_RESERVE - ONE_MICROSECOND, id="one-microsecond-below-reserve"
    ),
    pytest.param(ONE_SECOND, id="one-second"),
    pytest.param(NO_TIME, id="expired"),
]


class ControllableDeadline:
    def __init__(self, time_left: timedelta) -> None:
        self.time_left = time_left
        self.consultations = 0

    def remaining(self) -> timedelta:
        self.consultations += 1

        return self.time_left


class SendProbe:
    def __init__(self) -> None:
        self.sends = 0

    def attach_to(self, client: BaseClient) -> None:
        client.meta.events.register("before-send", self.count)

    def count(self, **_event: object) -> None:
        self.sends += 1


@dataclass(frozen=True, slots=True)
class HandlerScope:
    event_name: str
    registers_first: bool = False

    def attach(self, client: BaseClient, handler: Callable[..., None]) -> None:
        events = client.meta.events
        if self.registers_first:
            events.register_first(self.event_name, handler)
        else:
            events.register(self.event_name, handler)


GENERIC_SCOPE = HandlerScope("before-send")
SCOPED_HANDLERS = [
    pytest.param(HandlerScope("before-send.glue.GetDatabase"), id="operation-scope"),
    pytest.param(HandlerScope("before-send.glue"), id="service-scope"),
    pytest.param(
        HandlerScope("before-send.glue.GetDatabase", registers_first=True),
        id="operation-scope-registered-first",
    ),
]


class ThrottleThenSucceedEndpoint:
    def __init__(self) -> None:
        self.attempts = 0
        self.throttled_attempts = 1

    def attach_to(
        self, client: GlueClient, scope: HandlerScope = GENERIC_SCOPE
    ) -> None:
        before_send = cast(Callable[..., None], self.respond)
        scope.attach(client, before_send)

    def respond(self, request: AWSPreparedRequest, **_event: object) -> AWSResponse:
        self.attempts += 1
        if self.attempts <= self.throttled_attempts:
            return json_response(request, THROTTLED_STATUS, THROTTLED_BODY)

        return json_response(request, SUCCESS_STATUS, DATABASE_BODY)


class ConnectionFailure:
    def __init__(self) -> None:
        self.calls = 0

    def attach_to(self, client: GlueClient, scope: HandlerScope) -> None:
        scope.attach(client, self.fail)

    def fail(self, **_event: object) -> None:
        self.calls += 1
        raise EndpointConnectionError(endpoint_url=ENDPOINT_URL)


class RecordedSleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []
        self._deadline: ControllableDeadline | None = None
        self._times_left_afterwards: tuple[timedelta, ...] = ()

    def leave_time_after_sleeps(
        self, deadline: ControllableDeadline, *times_left: timedelta
    ) -> None:
        self._deadline = deadline
        self._times_left_afterwards = times_left

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        if self._deadline is not None:
            sleep_index = min(len(self.delays), len(self._times_left_afterwards)) - 1
            self._deadline.time_left = self._times_left_afterwards[sleep_index]


def json_response(request: AWSPreparedRequest, status: int, body: bytes) -> AWSResponse:
    headers = HTTPHeaders()
    headers.add_header("content-type", JSON_CONTENT_TYPE)
    raw = HTTPResponse(body=BytesIO(body), status=status, preload_content=False)

    return AWSResponse(str(request.url), status, headers, raw)


def guarded_s3_client(session: boto3.Session, guard: DeadlineGuard) -> S3Client:
    client = session.client("s3", config=client_config())
    guard.register(client)

    return client


def put_object_at(client: S3Client, key: str) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=OBJECT_CONTENT)


def stored_keys(client: S3Client) -> list[str]:
    listing = client.list_objects_v2(Bucket=BUCKET)

    return [item["Key"] for item in listing.get("Contents", [])]


def error_raised_by(call: Callable[[], object]) -> TransientError:
    with pytest.raises(TransientError) as raised:
        call()

    return raised.value


def guarded_table(session: boto3.Session, guard: DeadlineGuard) -> Table:
    resource = session.resource("dynamodb", config=client_config())
    guard.register(resource.meta.client)

    return resource.Table(TABLE_NAME)


@pytest.fixture
def deadline() -> ControllableDeadline:
    return ControllableDeadline(PLENTY_OF_TIME)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> RecordedSleeps:
    recorded = RecordedSleeps()
    monkeypatch.setattr(botocore_endpoint, "time", recorded)

    return recorded


@pytest.fixture
def inspection_client(aws_session: boto3.Session) -> Iterator[S3Client]:
    with mock_aws():
        client = aws_session.client("s3")
        client.create_bucket(Bucket=BUCKET)
        yield client


@pytest.fixture
def inspection_table(aws_session: boto3.Session) -> Iterator[Table]:
    with mock_aws():
        table = aws_session.resource("dynamodb").create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": TABLE_KEY, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": TABLE_KEY, "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield table


@pytest.fixture
def guarded_s3(
    aws_session: boto3.Session,
    inspection_client: S3Client,
    deadline: ControllableDeadline,
) -> S3Client:
    return guarded_s3_client(aws_session, DeadlineGuard(deadline))


class TestInvocationReserve:
    def test_is_the_client_timeouts_plus_the_batch_response_allowance(self) -> None:
        client_timeouts = timedelta(
            seconds=CONNECT_TIMEOUT_SECONDS + READ_TIMEOUT_SECONDS
        )

        assert client_timeouts + BATCH_RESPONSE_ALLOWANCE == INVOCATION_RESERVE

    def test_is_twenty_five_seconds(self) -> None:
        assert INVOCATION_RESERVE.total_seconds() == 25


class TestDeadlineGuardSending:
    @pytest.mark.parametrize("time_left", TIME_LEFT_THAT_IS_SENT)
    def test_sends_a_call_made_with_at_least_the_reserve_left(
        self,
        guarded_s3: S3Client,
        inspection_client: S3Client,
        deadline: ControllableDeadline,
        time_left: timedelta,
    ) -> None:
        deadline.time_left = time_left
        probe = SendProbe()
        probe.attach_to(guarded_s3)

        put_object_at(guarded_s3, OBJECT_KEY)

        assert stored_keys(inspection_client) == [OBJECT_KEY]
        assert probe.sends == 1

    @pytest.mark.parametrize("time_left", TIME_LEFT_THAT_IS_BLOCKED)
    def test_blocks_a_call_made_with_less_than_the_reserve_left(
        self,
        guarded_s3: S3Client,
        deadline: ControllableDeadline,
        time_left: timedelta,
    ) -> None:
        deadline.time_left = time_left

        with pytest.raises(TransientError):
            put_object_at(guarded_s3, OBJECT_KEY)

    def test_names_the_deadline_and_the_blocked_call_in_the_error(
        self, guarded_s3: S3Client, deadline: ControllableDeadline
    ) -> None:
        deadline.time_left = NO_TIME

        error = error_raised_by(lambda: put_object_at(guarded_s3, OBJECT_KEY))

        assert error.operation == DEADLINE_OPERATION
        assert error.error_code == "s3.PutObject"
        assert str(error) == "deadline failed transiently: s3.PutObject"

    def test_names_a_blocked_call_by_the_service_id_of_its_client(
        self, aws_session: boto3.Session, deadline: ControllableDeadline
    ) -> None:
        deadline.time_left = NO_TIME
        client = aws_session.client("events", config=client_config())
        DeadlineGuard(deadline).register(client)

        error = error_raised_by(lambda: client.put_events(Entries=[EVENT_ENTRY]))

        assert error.operation == DEADLINE_OPERATION
        assert error.error_code == "eventbridge.PutEvents"

    def test_names_a_blocked_call_of_a_json_service(
        self, aws_session: boto3.Session, deadline: ControllableDeadline
    ) -> None:
        deadline.time_left = NO_TIME
        client = aws_session.client("glue", config=client_config())
        DeadlineGuard(deadline).register(client)

        error = error_raised_by(lambda: client.get_database(Name=DATABASE))

        assert error.operation == DEADLINE_OPERATION
        assert error.error_code == "glue.GetDatabase"

    def test_names_a_blocked_call_of_a_service_with_a_hyphenated_id(
        self, aws_session: boto3.Session, deadline: ControllableDeadline
    ) -> None:
        deadline.time_left = NO_TIME
        client = aws_session.client("logs", config=client_config())
        DeadlineGuard(deadline).register(client)

        error = error_raised_by(
            lambda: client.put_log_events(
                logGroupName=LOG_GROUP, logStreamName=LOG_STREAM, logEvents=[LOG_EVENT]
            )
        )

        assert error.error_code == "cloudwatch-logs.PutLogEvents"

    def test_leaves_no_side_effect_when_it_blocks_a_call(
        self,
        guarded_s3: S3Client,
        inspection_client: S3Client,
        deadline: ControllableDeadline,
    ) -> None:
        deadline.time_left = INVOCATION_RESERVE - ONE_MICROSECOND
        probe = SendProbe()
        probe.attach_to(guarded_s3)

        error_raised_by(lambda: put_object_at(guarded_s3, OBJECT_KEY))

        assert stored_keys(inspection_client) == []
        assert probe.sends == 0

    def test_checks_every_call_against_the_time_left_at_that_moment(
        self,
        guarded_s3: S3Client,
        inspection_client: S3Client,
        deadline: ControllableDeadline,
    ) -> None:
        put_object_at(guarded_s3, OBJECT_KEY)
        deadline.time_left = INVOCATION_RESERVE - ONE_MICROSECOND

        error_raised_by(lambda: put_object_at(guarded_s3, OTHER_OBJECT_KEY))

        assert stored_keys(inspection_client) == [OBJECT_KEY]

    def test_does_not_retry_a_call_it_blocked(
        self,
        guarded_s3: S3Client,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
    ) -> None:
        deadline.time_left = INVOCATION_RESERVE - ONE_MICROSECOND

        error_raised_by(lambda: put_object_at(guarded_s3, OBJECT_KEY))

        assert deadline.consultations == 1
        assert sleeps.delays == []


class TestDeadlineGuardCustomReserve:
    def test_sends_at_a_custom_reserve_that_the_default_would_block(
        self,
        aws_session: boto3.Session,
        inspection_client: S3Client,
        deadline: ControllableDeadline,
    ) -> None:
        deadline.time_left = SMALL_CUSTOM_RESERVE
        client = guarded_s3_client(
            aws_session, DeadlineGuard(deadline, SMALL_CUSTOM_RESERVE)
        )

        put_object_at(client, OBJECT_KEY)

        assert stored_keys(inspection_client) == [OBJECT_KEY]

    def test_blocks_below_a_custom_reserve_that_the_default_would_send(
        self,
        aws_session: boto3.Session,
        inspection_client: S3Client,
        deadline: ControllableDeadline,
    ) -> None:
        deadline.time_left = LARGE_CUSTOM_RESERVE - ONE_MICROSECOND
        client = guarded_s3_client(
            aws_session, DeadlineGuard(deadline, LARGE_CUSTOM_RESERVE)
        )

        error = error_raised_by(lambda: put_object_at(client, OBJECT_KEY))

        assert error.error_code == "s3.PutObject"
        assert stored_keys(inspection_client) == []


class TestDeadlineGuardRetries:
    @pytest.fixture
    def endpoint(self) -> ThrottleThenSucceedEndpoint:
        return ThrottleThenSucceedEndpoint()

    @pytest.fixture
    def glue_client(
        self,
        aws_session: boto3.Session,
        deadline: ControllableDeadline,
        endpoint: ThrottleThenSucceedEndpoint,
    ) -> GlueClient:
        client = aws_session.client("glue", config=client_config())
        DeadlineGuard(deadline).register(client)
        endpoint.attach_to(client)

        return client

    def test_blocks_a_retry_when_the_backoff_sleep_leaves_less_than_the_reserve(
        self,
        glue_client: GlueClient,
        endpoint: ThrottleThenSucceedEndpoint,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
    ) -> None:
        deadline.time_left = INVOCATION_RESERVE + ONE_SECOND
        sleeps.leave_time_after_sleeps(deadline, INVOCATION_RESERVE - ONE_SECOND)

        error = error_raised_by(lambda: glue_client.get_database(Name=DATABASE))

        assert error.operation == DEADLINE_OPERATION
        assert error.error_code == "glue.GetDatabase"
        assert endpoint.attempts == 1
        assert len(sleeps.delays) == 1
        assert deadline.consultations == 2

    def test_checks_every_retry_and_not_only_the_first(
        self,
        glue_client: GlueClient,
        endpoint: ThrottleThenSucceedEndpoint,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
    ) -> None:
        endpoint.throttled_attempts = 2
        deadline.time_left = INVOCATION_RESERVE + ONE_SECOND
        sleeps.leave_time_after_sleeps(
            deadline, INVOCATION_RESERVE, INVOCATION_RESERVE - ONE_SECOND
        )

        error = error_raised_by(lambda: glue_client.get_database(Name=DATABASE))

        assert error.error_code == "glue.GetDatabase"
        assert endpoint.attempts == 2
        assert len(sleeps.delays) == 2
        assert deadline.consultations == 3

    def test_sends_a_retry_when_the_backoff_sleep_leaves_the_reserve(
        self,
        glue_client: GlueClient,
        endpoint: ThrottleThenSucceedEndpoint,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
    ) -> None:
        deadline.time_left = INVOCATION_RESERVE + ONE_SECOND
        sleeps.leave_time_after_sleeps(deadline, INVOCATION_RESERVE)

        response = glue_client.get_database(Name=DATABASE)

        assert response["Database"].get("Name") == DATABASE
        assert endpoint.attempts == 2
        assert len(sleeps.delays) == 1
        assert deadline.consultations == 2


class TestDeadlineGuardPrecedence:
    @pytest.fixture
    def glue_client(
        self, aws_session: boto3.Session, deadline: ControllableDeadline
    ) -> GlueClient:
        client = aws_session.client("glue", config=client_config())
        DeadlineGuard(deadline).register(client)

        return client

    @pytest.mark.parametrize("scope", SCOPED_HANDLERS)
    def test_consults_the_deadline_before_a_scoped_responder(
        self,
        glue_client: GlueClient,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
        scope: HandlerScope,
    ) -> None:
        deadline.time_left = NO_TIME
        endpoint = ThrottleThenSucceedEndpoint()
        endpoint.attach_to(glue_client, scope)

        error = error_raised_by(lambda: glue_client.get_database(Name=DATABASE))

        assert error.error_code == "glue.GetDatabase"
        assert endpoint.attempts == 0
        assert sleeps.delays == []
        assert deadline.consultations == 1

    @pytest.mark.parametrize("scope", SCOPED_HANDLERS)
    def test_consults_the_deadline_before_a_scoped_handler_raising_a_retryable_error(
        self,
        glue_client: GlueClient,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
        scope: HandlerScope,
    ) -> None:
        deadline.time_left = NO_TIME
        failure = ConnectionFailure()
        failure.attach_to(glue_client, scope)

        error = error_raised_by(lambda: glue_client.get_database(Name=DATABASE))

        assert error.error_code == "glue.GetDatabase"
        assert failure.calls == 0
        assert sleeps.delays == []
        assert deadline.consultations == 1

    @pytest.mark.parametrize("scope", SCOPED_HANDLERS)
    def test_checks_a_retry_before_a_scoped_handler_raising_a_retryable_error(
        self,
        glue_client: GlueClient,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
        scope: HandlerScope,
    ) -> None:
        deadline.time_left = INVOCATION_RESERVE + ONE_SECOND
        sleeps.leave_time_after_sleeps(deadline, INVOCATION_RESERVE - ONE_SECOND)
        failure = ConnectionFailure()
        failure.attach_to(glue_client, scope)

        error = error_raised_by(lambda: glue_client.get_database(Name=DATABASE))

        assert error.error_code == "glue.GetDatabase"
        assert failure.calls == 1
        assert len(sleeps.delays) == 1
        assert deadline.consultations == 2

    @pytest.mark.parametrize("scope", SCOPED_HANDLERS)
    def test_still_runs_scoped_handlers_while_time_is_left(
        self,
        glue_client: GlueClient,
        deadline: ControllableDeadline,
        sleeps: RecordedSleeps,
        scope: HandlerScope,
    ) -> None:
        endpoint = ThrottleThenSucceedEndpoint()
        endpoint.attach_to(glue_client, scope)

        response = glue_client.get_database(Name=DATABASE)

        assert response["Database"].get("Name") == DATABASE
        assert endpoint.attempts == 2
        assert len(sleeps.delays) == 1
        assert deadline.consultations == 2


class TestDeadlineGuardSeveralClients:
    def test_guards_each_client_against_its_own_deadline(
        self, aws_session: boto3.Session, inspection_client: S3Client
    ) -> None:
        expired = ControllableDeadline(NO_TIME)
        generous = ControllableDeadline(PLENTY_OF_TIME)
        expired_client = guarded_s3_client(aws_session, DeadlineGuard(expired))
        generous_client = guarded_s3_client(aws_session, DeadlineGuard(generous))

        error_raised_by(lambda: put_object_at(expired_client, OTHER_OBJECT_KEY))
        put_object_at(generous_client, OBJECT_KEY)

        assert stored_keys(inspection_client) == [OBJECT_KEY]

    def test_guards_every_client_a_guard_is_registered_on(
        self, aws_session: boto3.Session, inspection_client: S3Client
    ) -> None:
        expired = ControllableDeadline(NO_TIME)
        guard = DeadlineGuard(expired)
        first_client = guarded_s3_client(aws_session, guard)
        second_client = guarded_s3_client(aws_session, guard)

        error_raised_by(lambda: put_object_at(first_client, OBJECT_KEY))
        error_raised_by(lambda: put_object_at(second_client, OTHER_OBJECT_KEY))

        assert stored_keys(inspection_client) == []

    def test_does_not_guard_a_client_it_is_not_registered_on(
        self, aws_session: boto3.Session, inspection_client: S3Client
    ) -> None:
        guarded_s3_client(aws_session, DeadlineGuard(ControllableDeadline(NO_TIME)))

        put_object_at(inspection_client, OBJECT_KEY)

        assert stored_keys(inspection_client) == [OBJECT_KEY]


class TestDeadlineGuardRegistration:
    def test_is_harmless_to_register_the_same_guard_twice_on_a_client(
        self,
        aws_session: boto3.Session,
        inspection_client: S3Client,
        deadline: ControllableDeadline,
    ) -> None:
        guard = DeadlineGuard(deadline)
        client = guarded_s3_client(aws_session, guard)
        guard.register(client)

        put_object_at(client, OBJECT_KEY)
        deadline.time_left = NO_TIME
        error = error_raised_by(lambda: put_object_at(client, OTHER_OBJECT_KEY))

        assert stored_keys(inspection_client) == [OBJECT_KEY]
        assert error.error_code == "s3.PutObject"

    def test_blocks_when_any_guard_on_the_client_is_short_of_time(
        self, aws_session: boto3.Session, inspection_client: S3Client
    ) -> None:
        client = guarded_s3_client(
            aws_session, DeadlineGuard(ControllableDeadline(PLENTY_OF_TIME))
        )
        DeadlineGuard(ControllableDeadline(NO_TIME)).register(client)

        error_raised_by(lambda: put_object_at(client, OBJECT_KEY))

        assert stored_keys(inspection_client) == []


class TestDeadlineGuardPagination:
    @pytest.fixture
    def two_pages_of_keys(self, inspection_client: S3Client) -> None:
        put_object_at(inspection_client, OBJECT_KEY)
        put_object_at(inspection_client, OTHER_OBJECT_KEY)

    def test_checks_the_time_left_before_every_page(
        self,
        guarded_s3: S3Client,
        two_pages_of_keys: None,
        deadline: ControllableDeadline,
    ) -> None:
        paginator = guarded_s3.get_paginator("list_objects_v2")

        pages = list(paginator.paginate(Bucket=BUCKET, PaginationConfig=ONE_KEY_PAGES))

        assert len(pages) == 2
        assert deadline.consultations == 2

    def test_blocks_the_second_page_when_time_runs_short_after_the_first(
        self,
        guarded_s3: S3Client,
        two_pages_of_keys: None,
        deadline: ControllableDeadline,
    ) -> None:
        paginator = guarded_s3.get_paginator("list_objects_v2")
        pages = iter(paginator.paginate(Bucket=BUCKET, PaginationConfig=ONE_KEY_PAGES))
        first_page = next(pages)
        deadline.time_left = INVOCATION_RESERVE - ONE_MICROSECOND

        error = error_raised_by(lambda: next(pages))

        assert [item["Key"] for item in first_page["Contents"]] == [OBJECT_KEY]
        assert error.error_code == "s3.ListObjectsV2"


class TestDeadlineGuardOnResources:
    def test_sends_a_table_call_through_the_resource_client_with_time_left(
        self, aws_session: boto3.Session, inspection_table: Table
    ) -> None:
        table = guarded_table(
            aws_session, DeadlineGuard(ControllableDeadline(PLENTY_OF_TIME))
        )

        table.put_item(Item=FIRST_ITEM)

        assert inspection_table.scan()["Items"] == [FIRST_ITEM]

    def test_blocks_a_table_call_through_the_resource_client(
        self, aws_session: boto3.Session, inspection_table: Table
    ) -> None:
        table = guarded_table(aws_session, DeadlineGuard(ControllableDeadline(NO_TIME)))

        error = error_raised_by(lambda: table.put_item(Item=FIRST_ITEM))

        assert error.error_code == "dynamodb.PutItem"
        assert inspection_table.scan()["Items"] == []
