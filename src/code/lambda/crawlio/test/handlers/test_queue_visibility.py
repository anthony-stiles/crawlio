from collections.abc import Iterator
from contextlib import suppress
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from crawlio.handlers.queue_visibility import (
    QueueArn,
    QueueArnError,
    SqsQueueVisibilities,
)
from crawlio.ports.message_visibility import MessageHandle
from hypothesis import given
from hypothesis import strategies as st
from mypy_boto3_sqs import SQSClient

from .aws_fixtures import new_session

ACCOUNT = "123456789012"
OTHER_ACCOUNT = "210987654321"
QUEUE_NAME = "example-ingest"
OTHER_QUEUE_NAME = "example-audit"
QUEUE_ARN = f"arn:aws:sqs:us-east-1:{ACCOUNT}:{QUEUE_NAME}"
SAME_NAME_ARN = f"arn:aws:sqs:us-east-1:{OTHER_ACCOUNT}:{QUEUE_NAME}"
OTHER_QUEUE_ARN = f"arn:aws:sqs:us-east-1:{ACCOUNT}:{OTHER_QUEUE_NAME}"
QUEUE_URL = f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/{QUEUE_NAME}"
SAME_NAME_URL = f"https://sqs.us-east-1.amazonaws.com/{OTHER_ACCOUNT}/{QUEUE_NAME}"
OTHER_QUEUE_URL = f"https://sqs.us-east-1.amazonaws.com/{ACCOUNT}/{OTHER_QUEUE_NAME}"
NON_EXISTENT_QUEUE_CODE = "AWS.SimpleQueueService.NonExistentQueue"
FIVE_MINUTES = timedelta(minutes=5)
FIVE_MINUTES_IN_SECONDS = 300
HANDLE = MessageHandle("receipt-handle-1", 2)
OTHER_HANDLE = MessageHandle("receipt-handle-2", 1)

PARSEABLE_ARNS = [
    pytest.param(QUEUE_ARN, ACCOUNT, QUEUE_NAME, id="standard-queue"),
    pytest.param(
        f"arn:aws:sqs:eu-west-2:{ACCOUNT}:example-ingest.fifo",
        ACCOUNT,
        "example-ingest.fifo",
        id="fifo-queue",
    ),
    pytest.param(
        f"arn:aws-cn:sqs:cn-north-1:{ACCOUNT}:{QUEUE_NAME}",
        ACCOUNT,
        QUEUE_NAME,
        id="china-partition",
    ),
    pytest.param(
        f"arn:aws-us-gov:sqs:us-gov-west-1:{OTHER_ACCOUNT}:queue_1",
        OTHER_ACCOUNT,
        "queue_1",
        id="government-partition",
    ),
]
UNPARSEABLE_ARNS = [
    pytest.param("", id="empty"),
    pytest.param("example-ingest", id="a-bare-queue-name"),
    pytest.param(QUEUE_URL, id="a-queue-url"),
    pytest.param(
        f"arn:aws:sns:us-east-1:{ACCOUNT}:example-topic", id="another-service"
    ),
    pytest.param(f"arn:aws:sqs:us-east-1:{ACCOUNT}", id="no-queue-name-segment"),
    pytest.param(f"arn:aws:sqs:us-east-1:{ACCOUNT}:", id="empty-queue-name"),
    pytest.param(f"arn:aws:sqs:us-east-1::{QUEUE_NAME}", id="empty-account"),
    pytest.param(f"{QUEUE_ARN}:extra", id="extra-segment"),
    pytest.param(f"prefix-{QUEUE_ARN}", id="text-before-the-arn"),
    pytest.param(f"{QUEUE_ARN}\n", id="trailing-newline"),
    pytest.param(f"{QUEUE_ARN} ", id="trailing-space"),
    pytest.param(f"arn:aws:sqs:us-east-1:{ACCOUNT}:example ingest", id="space-in-name"),
    pytest.param(f"arn::sqs:us-east-1:{ACCOUNT}:{QUEUE_NAME}", id="empty-partition"),
    pytest.param(f"arn:aws:sqs::{ACCOUNT}:{QUEUE_NAME}", id="empty-region"),
    pytest.param(f"arn:aws:SQS:us-east-1:{ACCOUNT}:{QUEUE_NAME}", id="upper-service"),
    pytest.param(f"ARN:aws:sqs:us-east-1:{ACCOUNT}:{QUEUE_NAME}", id="upper-prefix"),
    pytest.param(
        f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:example", id="a-function-arn"
    ),
]
ARN_SEGMENTS = ["arn", "aws", "sqs", "us-east-1", ACCOUNT, QUEUE_NAME]
WHITESPACE = [" ", "\t", "\n", "\r"]
LOOKUP_FAILURE_CODES = [
    pytest.param(NON_EXISTENT_QUEUE_CODE, id="non-existent-queue"),
    pytest.param("AccessDenied", id="access-denied"),
    pytest.param("RequestThrottled", id="throttled"),
]


def stub_queue_url(
    stubber: Stubber, queue_name: str, account: str, queue_url: str
) -> None:
    stubber.add_response(
        "get_queue_url",
        {"QueueUrl": queue_url},
        {"QueueName": queue_name, "QueueOwnerAWSAccountId": account},
    )


def stub_postponement(stubber: Stubber, queue_url: str, handle: MessageHandle) -> None:
    stubber.add_response(
        "change_message_visibility_batch",
        {"Successful": [{"Id": "0"}], "Failed": []},
        {
            "QueueUrl": queue_url,
            "Entries": [
                {
                    "Id": "0",
                    "ReceiptHandle": handle.receipt_handle,
                    "VisibilityTimeout": FIVE_MINUTES_IN_SECONDS,
                }
            ],
        },
    )


@pytest.fixture
def sqs_client() -> SQSClient:
    return new_session().client("sqs")


@pytest.fixture
def stubber(sqs_client: SQSClient) -> Iterator[Stubber]:
    with Stubber(sqs_client) as active_stubber:
        yield active_stubber


@pytest.fixture
def queues(sqs_client: SQSClient) -> SqsQueueVisibilities:
    return SqsQueueVisibilities(sqs_client)


class TestQueueArn:
    @pytest.mark.parametrize(("arn", "account", "name"), PARSEABLE_ARNS)
    def test_reads_the_owner_account_and_queue_name_from_a_queue_arn(
        self, arn: str, account: str, name: str
    ) -> None:
        parsed = QueueArn.parse(arn)

        assert (parsed.account, parsed.name) == (account, name)

    @pytest.mark.parametrize("arn", UNPARSEABLE_ARNS)
    def test_rejects_text_that_is_not_a_queue_arn(self, arn: str) -> None:
        with pytest.raises(QueueArnError):
            QueueArn.parse(arn)

    def test_reports_a_rejected_arn_as_a_value_error(self) -> None:
        with pytest.raises(ValueError):
            QueueArn.parse("example-ingest")

    def test_treats_two_parses_of_one_arn_as_the_same_value(self) -> None:
        first = QueueArn.parse(QUEUE_ARN)
        second = QueueArn.parse(QUEUE_ARN)

        assert first == second
        assert hash(first) == hash(second)

    def test_tells_queues_of_different_accounts_apart(self) -> None:
        assert QueueArn.parse(QUEUE_ARN) != QueueArn.parse(SAME_NAME_ARN)

    @given(extra_segment=st.text())
    def test_rejects_any_queue_arn_followed_by_another_segment(
        self, extra_segment: str
    ) -> None:
        with pytest.raises(QueueArnError):
            QueueArn.parse(f"{QUEUE_ARN}:{extra_segment}")

    @given(
        position=st.integers(min_value=0, max_value=len(ARN_SEGMENTS) - 1),
        whitespace=st.sampled_from(WHITESPACE),
    )
    def test_rejects_any_queue_arn_with_whitespace_inside_a_segment(
        self, position: int, whitespace: str
    ) -> None:
        segments = list(ARN_SEGMENTS)
        segments[position] = whitespace + segments[position]

        with pytest.raises(QueueArnError):
            QueueArn.parse(":".join(segments))

    @given(
        partition=st.sampled_from(["aws", "aws-cn", "aws-us-gov"]),
        region=st.sampled_from(["us-east-1", "eu-west-2", "cn-north-1"]),
        account=st.from_regex(r"[0-9]{12}", fullmatch=True),
        name=st.from_regex(r"[A-Za-z0-9_-]{1,80}(\.fifo)?", fullmatch=True),
    )
    def test_round_trips_the_account_and_name_of_any_queue_arn(
        self, partition: str, region: str, account: str, name: str
    ) -> None:
        arn = f"arn:{partition}:sqs:{region}:{account}:{name}"

        parsed = QueueArn.parse(arn)

        assert (parsed.account, parsed.name) == (account, name)


class TestSqsQueueVisibilitiesResolution:
    def test_looks_the_queue_url_up_by_queue_name_and_owner_account(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)

        queues.visibility_for(QUEUE_ARN)

        stubber.assert_no_pending_responses()

    def test_looks_the_url_of_a_queue_in_another_account_up_under_that_account(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, OTHER_ACCOUNT, SAME_NAME_URL)

        queues.visibility_for(SAME_NAME_ARN)

        stubber.assert_no_pending_responses()

    def test_looks_the_url_up_once_however_often_the_queue_is_asked_for(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)

        for _ in range(3):
            queues.visibility_for(QUEUE_ARN)

        stubber.assert_no_pending_responses()

    def test_looks_up_each_queue_arn_separately(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stub_queue_url(stubber, OTHER_QUEUE_NAME, ACCOUNT, OTHER_QUEUE_URL)
        stub_queue_url(stubber, QUEUE_NAME, OTHER_ACCOUNT, SAME_NAME_URL)

        for arn in (QUEUE_ARN, OTHER_QUEUE_ARN, SAME_NAME_ARN):
            queues.visibility_for(arn)

        stubber.assert_no_pending_responses()

    def test_looks_the_url_up_again_after_a_lookup_failed(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stubber.add_client_error(
            "get_queue_url", service_error_code=NON_EXISTENT_QUEUE_CODE
        )
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        with suppress(Exception):
            queues.visibility_for(QUEUE_ARN)

        queues.visibility_for(QUEUE_ARN)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(("arn", "account", "name"), PARSEABLE_ARNS)
    def test_looks_the_url_up_by_name_and_account_whatever_the_partition_and_region(
        self,
        queues: SqsQueueVisibilities,
        stubber: Stubber,
        arn: str,
        account: str,
        name: str,
    ) -> None:
        stub_queue_url(stubber, name, account, f"https://queue.example/{name}")

        queues.visibility_for(arn)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("code", LOOKUP_FAILURE_CODES)
    def test_raises_the_client_error_of_a_failed_lookup(
        self, queues: SqsQueueVisibilities, stubber: Stubber, code: str
    ) -> None:
        stubber.add_client_error("get_queue_url", service_error_code=code)

        with pytest.raises(ClientError) as failure:
            queues.visibility_for(QUEUE_ARN)

        assert failure.value.response["Error"]["Code"] == code

    @pytest.mark.parametrize("code", LOOKUP_FAILURE_CODES)
    def test_postpones_on_the_url_of_the_lookup_that_succeeded_after_one_failed(
        self, queues: SqsQueueVisibilities, stubber: Stubber, code: str
    ) -> None:
        stubber.add_client_error("get_queue_url", service_error_code=code)
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stub_postponement(stubber, QUEUE_URL, HANDLE)
        with pytest.raises(ClientError):
            queues.visibility_for(QUEUE_ARN)

        queues.visibility_for(QUEUE_ARN)
        unpostponed = queues.visibility_for(QUEUE_ARN).postpone({HANDLE: FIVE_MINUTES})

        assert unpostponed == frozenset()
        stubber.assert_no_pending_responses()

    def test_looks_the_other_queues_up_after_one_lookup_failed(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stubber.add_client_error(
            "get_queue_url", service_error_code=NON_EXISTENT_QUEUE_CODE
        )
        stub_queue_url(stubber, OTHER_QUEUE_NAME, ACCOUNT, OTHER_QUEUE_URL)
        with pytest.raises(ClientError):
            queues.visibility_for(QUEUE_ARN)

        queues.visibility_for(OTHER_QUEUE_ARN)

        stubber.assert_no_pending_responses()

    def test_looks_each_queue_up_once_when_the_queues_are_asked_for_in_turn(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stub_queue_url(stubber, OTHER_QUEUE_NAME, ACCOUNT, OTHER_QUEUE_URL)

        for arn in (QUEUE_ARN, OTHER_QUEUE_ARN, QUEUE_ARN, OTHER_QUEUE_ARN):
            queues.visibility_for(arn)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("arn", UNPARSEABLE_ARNS)
    def test_refuses_a_queue_arn_it_cannot_parse_without_calling_aws(
        self, queues: SqsQueueVisibilities, stubber: Stubber, arn: str
    ) -> None:
        with pytest.raises(QueueArnError):
            queues.visibility_for(arn)

        stubber.assert_no_pending_responses()


class TestSqsQueueVisibilitiesPostponement:
    def test_postpones_messages_on_the_url_it_looked_up(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stub_postponement(stubber, QUEUE_URL, HANDLE)

        unpostponed = queues.visibility_for(QUEUE_ARN).postpone({HANDLE: FIVE_MINUTES})

        assert unpostponed == frozenset()
        stubber.assert_no_pending_responses()

    def test_postpones_on_the_url_it_cached_when_asked_for_the_queue_again(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stub_postponement(stubber, QUEUE_URL, HANDLE)
        stub_postponement(stubber, QUEUE_URL, OTHER_HANDLE)

        queues.visibility_for(QUEUE_ARN).postpone({HANDLE: FIVE_MINUTES})
        queues.visibility_for(QUEUE_ARN).postpone({OTHER_HANDLE: FIVE_MINUTES})

        stubber.assert_no_pending_responses()

    def test_postpones_each_queue_on_its_own_url(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stub_queue_url(stubber, QUEUE_NAME, OTHER_ACCOUNT, SAME_NAME_URL)
        stub_postponement(stubber, QUEUE_URL, HANDLE)
        stub_postponement(stubber, SAME_NAME_URL, OTHER_HANDLE)
        first = queues.visibility_for(QUEUE_ARN)
        second = queues.visibility_for(SAME_NAME_ARN)

        first.postpone({HANDLE: FIVE_MINUTES})
        second.postpone({OTHER_HANDLE: FIVE_MINUTES})

        stubber.assert_no_pending_responses()

    def test_reports_the_handles_the_queue_did_not_confirm(
        self, queues: SqsQueueVisibilities, stubber: Stubber
    ) -> None:
        stub_queue_url(stubber, QUEUE_NAME, ACCOUNT, QUEUE_URL)
        stubber.add_response(
            "change_message_visibility_batch",
            {
                "Successful": [],
                "Failed": [
                    {
                        "Id": "0",
                        "SenderFault": True,
                        "Code": "ReceiptHandleIsInvalid",
                    }
                ],
            },
        )

        unpostponed = queues.visibility_for(QUEUE_ARN).postpone({HANDLE: FIVE_MINUTES})

        assert unpostponed == frozenset({HANDLE})
