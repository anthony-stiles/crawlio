import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from io import StringIO
from pathlib import Path

import boto3
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.cli import main
from crawlio.cli.environment import CliEnvironment, CliResources, CliResourcesError
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.config.document import CrawlioConfig
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.identity import ObjectKey, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
)
from crawlio.ports.errors import TransientError

from ..handlers.aws_fixtures import ARCHIVE_URI, OBJECTS_TABLE, STATE_TABLE, new_session
from ..handlers.runtime_fixtures import (
    BUCKET,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    config_document,
    contract_named,
    create_inventory_table,
    inventory_config,
    new_memory_ports,
    put_inventory_object,
    table_entry,
)

CONFIG_FILE_NAME = "crawlio.config.json"
CONFIG_OBJECT_KEY = "config/crawlio.config.json"
CONFIG_OBJECT_URI = f"s3://{BUCKET}/{CONFIG_OBJECT_KEY}"
CHATTER_LOGGER_NAME = "crawlio.test.chatter"
DEBUG_MESSAGE = "chatter at debug"
INFO_MESSAGE = "chatter at info"
WARNING_MESSAGE = "chatter at warning"
RESOURCE_ENVIRONMENT = {
    STATE_TABLE_VARIABLE: STATE_TABLE,
    OBJECTS_TABLE_VARIABLE: OBJECTS_TABLE,
    ARCHIVE_URI_VARIABLE: ARCHIVE_URI,
}
TABLE_ARGUMENT = INVENTORY_REF.qualified_name
UNKNOWN_TABLE_ARGUMENT = f"{INVENTORY_REF.database}.missing"
EU_DIRECTORY_URI = f"s3://{BUCKET}/lake/inventory/region=eu/"
US_DIRECTORY_URI = f"s3://{BUCKET}/lake/inventory/region=us/"
STRAY_DIRECTORY_URI = f"s3://{BUCKET}/lake/inventory/stray/"
STRAY_OBJECT_KEY = "lake/inventory/stray/part-0.parquet"
EU_LINE = f"register eu {EU_DIRECTORY_URI}"
US_LINE = f"register us {US_DIRECTORY_URI}"
STRAY_LINE = f"report_violation - {STRAY_DIRECTORY_URI}"
DAY_20_LINE = (
    f"register 2026/10/20 s3://{BUCKET}/lake/inventory/year=2026/month=10/day=20/"
)
DAY_28_LINE = (
    f"register 2026/10/28 s3://{BUCKET}/lake/inventory/year=2026/month=10/day=28/"
)


@dataclass(frozen=True, slots=True)
class CliRun:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def stdout_lines(self) -> list[str]:
        return self.stdout.splitlines()

    @property
    def stderr_lines(self) -> list[str]:
        return self.stderr.splitlines()

    @property
    def logged_messages(self) -> list[str]:
        return [str(record["message"]) for record in self.logged_records()]

    def logged_records(self) -> list[dict[str, object]]:
        records = [json.loads(line) for line in self.stderr_lines]
        assert all(isinstance(record, dict) for record in records)

        return records

    def report(self) -> dict[str, object]:
        report = json.loads(self.stdout)
        assert isinstance(report, dict)

        return report

    def reported_error(self) -> dict[str, object]:
        error = self.report()["error"]
        assert isinstance(error, dict)

        return error


class FailingEnvironment(MemoryCliEnvironment):
    def __init__(self, failure: Exception) -> None:
        super().__init__(new_memory_ports())
        self._failure = failure

    def read_config(self, location: ObjectKey | Path) -> CrawlioConfig:
        raise self._failure


class ChattyEnvironment(MemoryCliEnvironment):
    def read_config(self, location: ObjectKey | Path) -> CrawlioConfig:
        chatter = logging.getLogger(CHATTER_LOGGER_NAME)
        chatter.debug(DEBUG_MESSAGE)
        chatter.info(INFO_MESSAGE)
        chatter.warning(WARNING_MESSAGE)

        return super().read_config(location)


class CatalogLookups(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.tables_asked_for: list[TableRef] = []

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self.tables_asked_for.append(ref)

        return super().get_table(ref)


class CountingSessions:
    def __init__(self, session: boto3.Session | None = None) -> None:
        self._session = session
        self.created = 0

    def __call__(self) -> boto3.Session:
        self.created += 1

        return new_session() if self._session is None else self._session


class ResourceRecordingEnvironment(MemoryCliEnvironment):
    def __init__(self, ports: InMemoryPorts, environment: Mapping[str, str]) -> None:
        super().__init__(ports, environment)
        self.resources_seen: list[CliResources] = []

    def full_ports(self, resources: CliResources) -> RuntimePorts:
        self.resources_seen.append(resources)

        return super().full_ports(resources)


class ThrottledCatalog(InMemoryCatalog):
    def get_table(self, ref: TableRef) -> CatalogTable | None:
        raise TransientError("get_table", "ThrottlingException")


class ThrottledPartitionWrites(InMemoryCatalog):
    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        raise TransientError("create_partitions", "ThrottlingException")


def memory_environment(
    memory: InMemoryPorts | None = None, environment: Mapping[str, str] | None = None
) -> MemoryCliEnvironment:
    ports = new_memory_ports() if memory is None else memory

    return MemoryCliEnvironment(ports, environment or {})


def run_cli(*arguments: str, environment: CliEnvironment | None = None) -> CliRun:
    stdout, stderr = StringIO(), StringIO()
    chosen = memory_environment() if environment is None else environment

    exit_code = main(list(arguments), environment=chosen, stdout=stdout, stderr=stderr)

    return CliRun(exit_code, stdout.getvalue(), stderr.getvalue())


def write_config(directory: Path, document: Mapping[str, object] | None = None) -> Path:
    return write_config_text(
        directory, json.dumps(config_document() if document is None else document)
    )


def write_config_text(directory: Path, text: str) -> Path:
    path = directory / CONFIG_FILE_NAME
    path.write_text(text)

    return path


def put_config_object(
    memory: InMemoryPorts, document: Mapping[str, object] | None = None
) -> str:
    text = json.dumps(config_document() if document is None else document)
    memory.objects.put(ObjectKey(BUCKET, CONFIG_OBJECT_KEY), text.encode())

    return CONFIG_OBJECT_URI


def resource_problems() -> CliResourcesError:
    try:
        CliResources.resolve({}, None, None, None)
    except CliResourcesError as error:
        return error
    raise AssertionError("resolving nothing should have been refused")


def resourced_environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return memory_environment(memory, RESOURCE_ENVIRONMENT)


def daily_inventory_document(lookback_hours: int) -> dict[str, object]:
    settings: dict[str, object] = {
        "partitionKeys": [
            {"name": "year", "segment": "year={value}"},
            {"name": "month", "segment": "month={value}"},
            {"name": "day", "segment": "day={value}"},
        ],
        "reconcile": {"lookbackHours": lookback_hours},
    }

    return config_document(tables=[table_entry(INVENTORY, **settings)])


def put_stray_object(memory: InMemoryPorts) -> None:
    memory.objects.put(ObjectKey(BUCKET, STRAY_OBJECT_KEY), b"stray")


def region_directory(region: str) -> S3Location:
    return S3Location(BUCKET, f"lake/inventory/region={region}/")


def catalog_partition_without_data(memory: InMemoryPorts, region: str) -> None:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None
    partition = CatalogPartition((region,), region_directory(region))
    memory.catalog.create_partitions(table, [partition])


def save_empty_candidate(
    memory: InMemoryPorts, region: str, empty_since: datetime
) -> None:
    partition = PartitionRef(INVENTORY_REF, ("region",), (region,))
    memory.state.save_partition(
        PartitionState(
            partition,
            PartitionStatus.EMPTY_CANDIDATE,
            region_directory(region),
            empty_since,
            empty_since,
        )
    )


def seed_every_action(memory: InMemoryPorts) -> None:
    config = inventory_config()
    create_inventory_table(memory, config)
    put_inventory_object(memory, region="eu")
    catalog_partition_without_data(memory, "fr")
    catalog_partition_without_data(memory, "de")
    removal_grace = contract_named(config, INVENTORY).removal_grace
    save_empty_candidate(memory, "de", NOW - removal_grace)
    put_stray_object(memory)
