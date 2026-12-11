from collections.abc import Callable
from typing import NoReturn

import boto3
import pytest
from boto3.dynamodb.conditions import ConditionExpressionBuilder
from botocore.awsrequest import AWSPreparedRequest
from botocore.httpsession import URLLib3Session

PLACEHOLDER_BUILDERS = ("_build_name_placeholder", "_build_value_placeholder")
REGION = "us-east-1"
FAKE_CREDENTIAL_VALUE = "testing"
FAKE_CREDENTIAL_VARIABLES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
)
LEAKING_VARIABLES = ("AWS_PROFILE", "AWS_ENDPOINT_URL")


class RealAwsCallBlocked(RuntimeError):
    def __init__(self, method: str, url: str) -> None:
        super().__init__(f"Real AWS call blocked: {method} {url}")


def refuse_to_send(_session: URLLib3Session, request: AWSPreparedRequest) -> NoReturn:
    raise RealAwsCallBlocked(str(request.method), str(request.url))


@pytest.fixture(autouse=True)
def fake_aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in FAKE_CREDENTIAL_VARIABLES:
        monkeypatch.setenv(variable, FAKE_CREDENTIAL_VALUE)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    for variable in LEAKING_VARIABLES:
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture(scope="session")
def aws_session() -> boto3.Session:
    return boto3.Session(
        aws_access_key_id=FAKE_CREDENTIAL_VALUE,
        aws_secret_access_key=FAKE_CREDENTIAL_VALUE,
        aws_session_token=FAKE_CREDENTIAL_VALUE,
        region_name=REGION,
    )


@pytest.fixture(autouse=True)
def block_real_aws_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(URLLib3Session, "send", refuse_to_send)


@pytest.fixture
def interrupt_expression_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Callable[[], object]], None]:
    def interrupt_with(interruption: Callable[[], object]) -> None:
        interrupting = False

        def after_each_placeholder(build: Callable[..., str]) -> Callable[..., str]:
            def interrupted(*arguments: object, **options: object) -> str:
                nonlocal interrupting
                placeholder = build(*arguments, **options)
                if not interrupting:
                    interrupting = True
                    try:
                        interruption()
                    finally:
                        interrupting = False

                return placeholder

            return interrupted

        for name in PLACEHOLDER_BUILDERS:
            monkeypatch.setattr(
                ConditionExpressionBuilder,
                name,
                after_each_placeholder(getattr(ConditionExpressionBuilder, name)),
            )

    return interrupt_with
