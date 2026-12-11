import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import boto3

from crawlio.adapters.aws.client_config import client_config
from crawlio.adapters.aws.deadline_guard import DeadlineGuard
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.aws.dynamo_state_store import DynamoStateStore
from crawlio.adapters.aws.eventbridge_sink import EventBridgeSink
from crawlio.adapters.aws.glue_catalog import GlueCatalog
from crawlio.adapters.aws.glue_table_versions import GlueTableVersions
from crawlio.adapters.aws.log_sink import LogSink
from crawlio.adapters.aws.s3_archive import S3Archive
from crawlio.adapters.aws.s3_object_store import S3ObjectStore
from crawlio.application.sinks_from_config import (
    EventBridgeSinkFactory,
    LogSinkFactory,
)
from crawlio.config.document import EventBridgeSinkConfig, LogSinkConfig
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.handlers.invocation_deadline import NO_DEADLINE
from crawlio.handlers.queue_visibility import SqsQueueVisibilities
from crawlio.handlers.runtime import RuntimePorts
from crawlio.handlers.settings import RuntimeSettings
from crawlio.ports.clock import Clock
from crawlio.ports.deadline import InvocationDeadline

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource
    from mypy_boto3_events import EventBridgeClient
    from mypy_boto3_glue import GlueClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_sqs import SQSClient

EVENTS_LOGGER_NAME = "crawlio.events"


@dataclass(frozen=True, slots=True)
class AwsClients:
    s3: S3Client
    glue: GlueClient
    events: EventBridgeClient
    dynamodb: DynamoDBServiceResource
    sqs: SQSClient

    @classmethod
    def from_session(
        cls, session: boto3.Session, deadline: InvocationDeadline = NO_DEADLINE
    ) -> AwsClients:
        config = client_config()
        clients = cls(
            s3=session.client("s3", config=config),
            glue=session.client("glue", config=config),
            events=session.client("events", config=config),
            dynamodb=session.resource("dynamodb", config=config),
            sqs=session.client("sqs", config=config),
        )
        guard = DeadlineGuard(deadline)
        for client in (
            clients.s3,
            clients.glue,
            clients.events,
            clients.dynamodb.meta.client,
            clients.sqs,
        ):
            guard.register(client)

        return clients


@dataclass(frozen=True, slots=True)
class AwsSinkFactories:
    log_sink: LogSinkFactory
    eventbridge_sink: EventBridgeSinkFactory

    @classmethod
    def over(cls, events: EventBridgeClient) -> AwsSinkFactories:
        return cls(
            log_sink=_events_logger_sink,
            eventbridge_sink=_EventBridgeSinks(events).create,
        )


def _events_logger_sink(_config: LogSinkConfig) -> LogSink:
    return LogSink(logging.getLogger(EVENTS_LOGGER_NAME))


class _EventBridgeSinks:
    def __init__(self, events: EventBridgeClient) -> None:
        self._events = events

    def create(self, config: EventBridgeSinkConfig) -> EventBridgeSink:
        return EventBridgeSink(
            self._events, config.bus_name, name=f"eventbridge:{config.bus_name}"
        )


class AwsPorts:
    def __init__(
        self, clients: AwsClients, settings: RuntimeSettings, clock: Clock
    ) -> None:
        self._clients = clients
        self._settings = settings
        self._clock = clock

    def ports(self) -> RuntimePorts:
        clients, settings = self._clients, self._settings
        sinks = AwsSinkFactories.over(clients.events)

        return RuntimePorts(
            catalog=GlueCatalog(clients.glue),
            objects=S3ObjectStore(clients.s3),
            state=DynamoStateStore(clients.dynamodb.Table(settings.state_table)),
            receipts=DynamoReceiptStore(
                clients.dynamodb.Table(settings.objects_table), self._clock
            ),
            archive=S3Archive(clients.s3, settings.archive),
            table_versions=GlueTableVersions(clients.glue),
            clock=self._clock,
            footer_decoder=PyArrowFooterDecoder(),
            queues=SqsQueueVisibilities(clients.sqs),
            log_sink=sinks.log_sink,
            eventbridge_sink=sinks.eventbridge_sink,
        )
