import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from crawlio.adapters.aws.sqs_message_visibility import SqsMessageVisibility
from crawlio.ports.message_visibility import MessageVisibility

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

__all__ = [
    "QueueArn",
    "QueueArnError",
    "QueueVisibilities",
    "SqsQueueVisibilities",
]

QUEUE_ARN_PATTERN = re.compile(
    r"arn:[^:\s]+:sqs:[^:\s]+:(?P<account>[^:\s]+):(?P<name>[^:\s]+)"
)


class QueueArnError(ValueError):
    pass


class QueueVisibilities(Protocol):
    def visibility_for(self, queue_arn: str) -> MessageVisibility: ...


@dataclass(frozen=True, slots=True)
class QueueArn:
    account: str
    name: str

    @classmethod
    def parse(cls, text: str) -> QueueArn:
        matched = QUEUE_ARN_PATTERN.fullmatch(text)
        if matched is None:
            raise QueueArnError(f"not an SQS queue ARN: {text!r}")

        return cls(matched["account"], matched["name"])


class SqsQueueVisibilities:
    def __init__(self, client: SQSClient) -> None:
        self._client = client
        self._urls: dict[QueueArn, str] = {}

    def visibility_for(self, queue_arn: str) -> MessageVisibility:
        queue = QueueArn.parse(queue_arn)

        return SqsMessageVisibility(self._client, self._url_of(queue))

    def _url_of(self, queue: QueueArn) -> str:
        if queue not in self._urls:
            self._urls[queue] = self._look_up_url(queue)

        return self._urls[queue]

    def _look_up_url(self, queue: QueueArn) -> str:
        response = self._client.get_queue_url(
            QueueName=queue.name, QueueOwnerAWSAccountId=queue.account
        )

        return response["QueueUrl"]
