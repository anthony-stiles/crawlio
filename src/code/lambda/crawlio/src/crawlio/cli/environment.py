import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Protocol

import boto3

from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.aws.dynamo_state_store import DynamoStateStore
from crawlio.adapters.aws.glue_catalog import GlueCatalog
from crawlio.adapters.aws.glue_table_versions import GlueTableVersions
from crawlio.adapters.aws.s3_archive import S3Archive
from crawlio.adapters.aws.s3_object_store import S3ObjectStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.system.clock import SystemClock
from crawlio.cli.aws_clients import LazyAwsClients
from crawlio.cli.resources import CliResources, CliResourcesError
from crawlio.config.document import CrawlioConfig
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.handlers.aws_runtime import AwsSinkFactories
from crawlio.handlers.config_source import ConfigSource, S3ConfigObjects
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.archive import Archive
from crawlio.ports.table_versions import TableVersions

__all__ = [
    "AwsCliEnvironment",
    "CliEnvironment",
    "CliResources",
    "CliResourcesError",
]

CORRELATION_ID_PREFIX = "cli-"


class CliEnvironment(Protocol):
    def read_config(self, location: ObjectKey | Path) -> CrawlioConfig: ...

    def catalog_ports(self, offline: bool) -> RuntimePorts: ...

    def full_ports(self, resources: CliResources) -> RuntimePorts: ...

    def table_versions(self) -> TableVersions: ...

    def export_archive(self, location: S3Location) -> Archive: ...

    def correlation_id(self) -> str: ...

    def resources(
        self,
        state_table: str | None,
        objects_table: str | None,
        archive: str | None,
    ) -> CliResources: ...


class AwsCliEnvironment:
    def __init__(
        self,
        environment: Mapping[str, str],
        session_factory: Callable[[], boto3.Session] = boto3.Session,
    ) -> None:
        self._environment = environment
        self._clients = LazyAwsClients(session_factory)
        self._clock = SystemClock()
        self._config_source = ConfigSource(S3ConfigObjects(lambda: self._clients.s3))

    def read_config(self, location: ObjectKey | Path) -> CrawlioConfig:
        return self._config_source.load(location)

    def catalog_ports(self, offline: bool) -> RuntimePorts:
        ports = replace(self._stand_in_ports(), objects=S3ObjectStore(self._clients.s3))
        if offline:
            return ports

        return replace(ports, catalog=GlueCatalog(self._clients.glue))

    def full_ports(self, resources: CliResources) -> RuntimePorts:
        clients = self._clients
        sinks = AwsSinkFactories.over(clients.events)

        return replace(
            self.catalog_ports(offline=False),
            state=DynamoStateStore(clients.dynamodb.Table(resources.state_table)),
            receipts=DynamoReceiptStore(
                clients.dynamodb.Table(resources.objects_table), self._clock
            ),
            archive=S3Archive(clients.s3, resources.archive),
            table_versions=self.table_versions(),
            log_sink=sinks.log_sink,
            eventbridge_sink=sinks.eventbridge_sink,
        )

    def table_versions(self) -> TableVersions:
        return GlueTableVersions(self._clients.glue)

    def export_archive(self, location: S3Location) -> Archive:
        return S3Archive(self._clients.s3, location)

    def correlation_id(self) -> str:
        return f"{CORRELATION_ID_PREFIX}{uuid.uuid4().hex}"

    def resources(
        self,
        state_table: str | None,
        objects_table: str | None,
        archive: str | None,
    ) -> CliResources:
        return CliResources.resolve(
            self._environment, state_table, objects_table, archive
        )

    def _stand_in_ports(self) -> RuntimePorts:
        memory = InMemoryPorts(ManualClock(self._clock.now()))

        return replace(memory.ports(), clock=self._clock)
