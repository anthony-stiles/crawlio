from collections.abc import Callable
from functools import cached_property
from typing import TYPE_CHECKING

import boto3

from crawlio.adapters.aws.client_config import ClientConfig, client_config

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource
    from mypy_boto3_events import EventBridgeClient
    from mypy_boto3_glue import GlueClient
    from mypy_boto3_s3 import S3Client


class LazyAwsClients:
    def __init__(self, session_factory: Callable[[], boto3.Session]) -> None:
        self._session_factory = session_factory
        self._config: ClientConfig = client_config()

    @cached_property
    def session(self) -> boto3.Session:
        return self._session_factory()

    @cached_property
    def s3(self) -> S3Client:
        return self.session.client("s3", config=self._config)

    @cached_property
    def glue(self) -> GlueClient:
        return self.session.client("glue", config=self._config)

    @cached_property
    def events(self) -> EventBridgeClient:
        return self.session.client("events", config=self._config)

    @cached_property
    def dynamodb(self) -> DynamoDBServiceResource:
        return self.session.resource("dynamodb", config=self._config)
