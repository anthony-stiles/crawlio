from collections.abc import Callable
from datetime import timedelta
from io import BytesIO
from typing import cast

import boto3
import pytest
from botocore import endpoint as botocore_endpoint
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.compat import HTTPHeaders
from botocore.exceptions import ClientError
from crawlio.adapters.aws.client_config import client_config
from mypy_boto3_glue import GlueClient
from urllib3 import HTTPResponse

RETRY_MODE = "standard"
CONNECT_TIMEOUT_SECONDS = 2
READ_TIMEOUT_SECONDS = 20
ATTEMPTS_PER_CALL = 6
THROTTLED_STATUS = 400
THROTTLED_BODY = b'{"__type": "ThrottlingException", "message": "Rate exceeded"}'
GET_DATABASE_EVENT = "before-send.glue.GetDatabase"
DATABASE = "example_db"
GENEROUS_DEADLINE = timedelta(minutes=5)
NON_POSITIVE_REMAINING = [
    pytest.param(timedelta(0), id="zero"),
    pytest.param(timedelta(microseconds=-1), id="one-microsecond-past"),
    pytest.param(timedelta(seconds=-30), id="thirty-seconds-past"),
]
REMAINING_CAPS = [
    pytest.param(0.25, 0.25, 0.25, id="quarter-second-keeps-fraction"),
    pytest.param(1.5, 1.5, 1.5, id="below-connect-timeout"),
    pytest.param(2.0, 2.0, 2.0, id="exactly-connect-timeout"),
    pytest.param(2.5, 2.0, 2.5, id="just-above-connect-timeout"),
    pytest.param(7.25, 2.0, 7.25, id="between-timeouts-keeps-fraction"),
    pytest.param(20.0, 2.0, 20.0, id="exactly-read-timeout"),
    pytest.param(20.5, 2.0, 20.0, id="just-above-read-timeout"),
    pytest.param(900.0, 2.0, 20.0, id="far-above-read-timeout"),
]


class ThrottlingEndpoint:
    def __init__(self) -> None:
        self.attempts = 0

    def attach_to(self, client: GlueClient) -> None:
        before_send = cast(Callable[..., None], self.respond)
        client.meta.events.register(GET_DATABASE_EVENT, before_send)

    def respond(self, request: AWSPreparedRequest, **_event: object) -> AWSResponse:
        self.attempts += 1
        headers = HTTPHeaders()
        headers.add_header("content-type", "application/x-amz-json-1.1")
        raw = HTTPResponse(
            body=BytesIO(THROTTLED_BODY),
            status=THROTTLED_STATUS,
            preload_content=False,
        )

        return AWSResponse(str(request.url), THROTTLED_STATUS, headers, raw)


class RecordedSleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> RecordedSleeps:
    recorded = RecordedSleeps()
    monkeypatch.setattr(botocore_endpoint, "time", recorded)

    return recorded


class TestClientConfigDefaults:
    def test_uses_the_standard_retry_mode(self) -> None:
        assert client_config().retries.get("mode") == RETRY_MODE

    def test_uses_the_default_connect_and_read_timeouts(self) -> None:
        config = client_config()

        assert config.connect_timeout == CONNECT_TIMEOUT_SECONDS
        assert config.read_timeout == READ_TIMEOUT_SECONDS

    def test_treats_an_explicit_none_like_no_deadline(self) -> None:
        config = client_config(None)

        assert config.retries.get("mode") == RETRY_MODE
        assert config.connect_timeout == CONNECT_TIMEOUT_SECONDS
        assert config.read_timeout == READ_TIMEOUT_SECONDS


class TestClientConfigDeadline:
    @pytest.mark.parametrize(
        ("remaining_seconds", "expected_connect", "expected_read"), REMAINING_CAPS
    )
    def test_caps_each_timeout_at_the_remaining_time(
        self, remaining_seconds: float, expected_connect: float, expected_read: float
    ) -> None:
        config = client_config(timedelta(seconds=remaining_seconds))

        assert config.connect_timeout == expected_connect
        assert config.read_timeout == expected_read

    def test_keeps_millisecond_precision(self) -> None:
        config = client_config(timedelta(milliseconds=1234))

        assert config.connect_timeout == pytest.approx(1.234)
        assert config.read_timeout == pytest.approx(1.234)

    @pytest.mark.parametrize("remaining", [timedelta(seconds=1), GENEROUS_DEADLINE])
    def test_keeps_the_retry_mode_whatever_the_deadline(
        self, remaining: timedelta
    ) -> None:
        assert client_config(remaining).retries.get("mode") == RETRY_MODE

    @pytest.mark.parametrize("remaining", NON_POSITIVE_REMAINING)
    def test_rejects_a_deadline_that_is_not_positive(
        self, remaining: timedelta
    ) -> None:
        with pytest.raises(ValueError):
            client_config(remaining)


class TestClientConfigRetryBehaviour:
    @pytest.mark.parametrize(
        "remaining", [pytest.param(None, id="no-deadline"), GENEROUS_DEADLINE]
    )
    def test_client_makes_six_attempts_on_a_throttled_call(
        self,
        aws_session: boto3.Session,
        sleeps: RecordedSleeps,
        remaining: timedelta | None,
    ) -> None:
        endpoint = ThrottlingEndpoint()
        client = aws_session.client("glue", config=client_config(remaining))
        endpoint.attach_to(client)

        with pytest.raises(ClientError) as raised:
            client.get_database(Name=DATABASE)

        assert raised.value.response["Error"].get("Code") == "ThrottlingException"
        assert endpoint.attempts == ATTEMPTS_PER_CALL
        assert len(sleeps.delays) == ATTEMPTS_PER_CALL - 1
