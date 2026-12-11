import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO

import pyarrow as pa
import pyarrow.parquet as pq
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import CrawlioConfig, EventBridgeSinkConfig, LogSinkConfig
from crawlio.config.loader import ConfigLoader, JsonReader
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    Envelope,
    EventType,
    PartitionAvailable,
    RegisteredObject,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.schema import Column, Schema
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import CrawlioRuntime, RuntimePorts
from crawlio.ports.event_sink import EventSink, PublishResult

DEPLOYMENT = "example-prod"
BUCKET = "example-lake"
DATABASE = "example_db"
OTHER_DATABASE = "example_db_archive"
BUS_NAME = "crawlio-events"
OTHER_BUS_NAME = "crawlio-audit"
CRAWLIO_VERSION = "1.2.3"
CORRELATION_ID = "message-1"
NOW = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)

INVENTORY = "inventory"
RATES = "rates"
CUSTOMERS = "customers"
INVENTORY_REF = TableRef(DATABASE, INVENTORY)
SHADOW_REF = TableRef(OTHER_DATABASE, INVENTORY)
REGION_VALUES = ("us",)
REGION_DIRECTORY = S3Location(BUCKET, "lake/inventory/region=us/")

INVENTORY_SCHEMA = Schema((Column.of("id", "bigint"), Column.of("name", "string")))
INVENTORY_WITH_QUANTITY = INVENTORY_SCHEMA.with_columns((Column.of("quantity", "int"),))
INVENTORY_ARROW = pa.schema([("id", pa.int64()), ("name", pa.string())])
QUANTITY_ARROW = pa.schema(
    [("id", pa.int64()), ("name", pa.string()), ("quantity", pa.int32())]
)


BOOTSTRAP_EVOLUTION: dict[str, object] = {"preset": "additive", "bootstrap": True}
BOOTSTRAP_EVENT_TYPES = [EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE]


class UnreachableSink:
    def __init__(self, name: str, reason: str) -> None:
        self._name = name
        self._reason = reason

    @property
    def name(self) -> str:
        return self._name

    def publish(self, _envelopes: Sequence[Envelope]) -> PublishResult:
        raise ConnectionError(self._reason)


class FlakySink:
    def __init__(self, name: str, failures: int) -> None:
        self._recorder = RecordingSink(name)
        self._remaining_failures = failures

    @property
    def name(self) -> str:
        return self._recorder.name

    @property
    def published(self) -> tuple[Envelope, ...]:
        return self._recorder.published

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise ConnectionError("bus unreachable")

        return self._recorder.publish(envelopes)


class SinkFactoryCalls:
    def __init__(self, memory: InMemoryPorts) -> None:
        self._memory = memory
        self.log_sink_count = 0
        self.bus_names: list[str] = []

    def ports(self) -> RuntimePorts:
        return replace(
            self._memory.ports(),
            log_sink=self._log_sink,
            eventbridge_sink=self._eventbridge_sink,
        )

    def _log_sink(self, config: LogSinkConfig) -> RecordingSink:
        self.log_sink_count += 1

        return self._memory.log_sink(config)

    def _eventbridge_sink(self, config: EventBridgeSinkConfig) -> RecordingSink:
        self.bus_names.append(config.bus_name)

        return self._memory.eventbridge_sink(config)


class DroppableCatalog(InMemoryCatalog):
    def drop_table(self, ref: TableRef) -> None:
        self._tables.pop(ref, None)
        self._partitions.pop(ref, None)


def table_entry(name: str, **settings: object) -> dict[str, object]:
    return {
        "name": name,
        "location": f"s3://{BUCKET}/lake/{name}/",
        "format": {"type": "parquet"},
        **settings,
    }


def log_sink() -> dict[str, object]:
    return {"type": "log"}


def event_bus_sink(bus_name: str = BUS_NAME) -> dict[str, object]:
    return {"type": "eventbridge", "busName": bus_name}


def filtered_sink(
    sink: Mapping[str, object], **sink_filter: Sequence[str]
) -> dict[str, object]:
    return {**sink, "filter": dict(sink_filter)}


def config_document(
    tables: Sequence[Mapping[str, object]] | None = None,
    sinks: Sequence[Mapping[str, object]] | None = None,
    evolution: Mapping[str, object] | None = None,
    mode: str | None = None,
) -> dict[str, object]:
    defaults: dict[str, object] = {
        "database": DATABASE,
        "partitionKeys": [{"name": "region", "segment": "region={value}"}],
    }
    if evolution is not None:
        defaults["evolution"] = evolution
    if mode is not None:
        defaults["mode"] = mode
    document: dict[str, object] = {
        "version": 1,
        "deployment": DEPLOYMENT,
        "defaults": defaults,
        "tables": list(tables or [table_entry(INVENTORY)]),
    }
    if sinks is not None:
        document["sinks"] = list(sinks)

    return document


def parse_config(document: Mapping[str, object]) -> CrawlioConfig:
    return ConfigLoader().parse(json.dumps(document))


def overlapping_config() -> CrawlioConfig:
    document = config_document(
        tables=[
            table_entry(INVENTORY),
            table_entry(RATES, location=f"s3://{BUCKET}/lake/{INVENTORY}/{RATES}/"),
        ]
    )

    return ConfigLoader().validate_shape(JsonReader().read(json.dumps(document)))


def inventory_config(
    sinks: Sequence[Mapping[str, object]] | None = None,
    evolution: Mapping[str, object] | None = None,
) -> CrawlioConfig:
    return parse_config(config_document(sinks=sinks, evolution=evolution))


def bootstrapping_config(
    sinks: Sequence[Mapping[str, object]] | None = None,
) -> CrawlioConfig:
    return inventory_config(sinks, BOOTSTRAP_EVOLUTION)


def inventory_mode_config(
    table_settings: Mapping[str, object],
    default_mode: str | None = None,
    sinks: Sequence[Mapping[str, object]] | None = None,
) -> CrawlioConfig:
    document = config_document(
        tables=[table_entry(INVENTORY, **table_settings)],
        sinks=sinks,
        evolution=BOOTSTRAP_EVOLUTION,
        mode=default_mode,
    )

    return parse_config(document)


def optional_integrity(integrity: str | None) -> dict[str, str]:
    if integrity is None:
        return {}

    return {"integrity": integrity}


def integrity_config(
    default_integrity: str | None = None,
    table_integrities: Mapping[str, str | None] | None = None,
) -> CrawlioConfig:
    configured = table_integrities or {INVENTORY: None}
    tables = [
        table_entry(name, **optional_integrity(integrity))
        for name, integrity in configured.items()
    ]
    document = config_document(tables=tables)
    defaults = document["defaults"]
    assert isinstance(defaults, Mapping)

    return parse_config(
        {**document, "defaults": {**defaults, **optional_integrity(default_integrity)}}
    )


def additive_config() -> CrawlioConfig:
    return inventory_config(evolution={"preset": "additive"})


def event_bus_config(bus_name: str) -> EventBridgeSinkConfig:
    config = inventory_config(sinks=[event_bus_sink(bus_name)])

    return next(
        sink for sink in config.sinks if isinstance(sink, EventBridgeSinkConfig)
    )


def log_sink_config() -> LogSinkConfig:
    config = inventory_config(sinks=[log_sink()])

    return next(sink for sink in config.sinks if isinstance(sink, LogSinkConfig))


def contract_named(config: CrawlioConfig, name: str) -> TableContract:
    contracts = ContractBuilder().build(config)

    return next(contract for contract in contracts if contract.name == name)


def new_memory_ports() -> InMemoryPorts:
    return InMemoryPorts(ManualClock(NOW))


def new_versioned_memory_ports() -> InMemoryPorts:
    return InMemoryPorts(ManualClock(NOW), versioned_objects=True)


def memory_ports_with_droppable_catalog() -> tuple[InMemoryPorts, DroppableCatalog]:
    memory = new_memory_ports()
    catalog = DroppableCatalog()
    memory.catalog = catalog

    return memory, catalog


def change_schema_outside_crawlio(
    memory: InMemoryPorts, schema: Schema = INVENTORY_WITH_QUANTITY
) -> None:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None
    memory.catalog.update_schema(table, schema)


def build_runtime(
    memory: InMemoryPorts, config: CrawlioConfig, dry_run: bool = False
) -> CrawlioRuntime:
    return CrawlioRuntime(config, memory.ports(), dry_run, CRAWLIO_VERSION)


def with_event_bus_sink(ports: RuntimePorts, sink: EventSink) -> RuntimePorts:
    return replace(ports, eventbridge_sink=lambda _config: sink)


def create_inventory_table(
    memory: InMemoryPorts, config: CrawlioConfig, schema: Schema = INVENTORY_SCHEMA
) -> None:
    contract = contract_named(config, INVENTORY)
    memory.catalog.create_table(StorageFormats().new_table(contract, schema))


def inventory_parquet(row_count: int = 3) -> bytes:
    identifiers = list(range(row_count))
    table = pa.table(
        {"id": identifiers, "name": [f"item-{number}" for number in identifiers]},
        schema=INVENTORY_ARROW,
    )

    return parquet_of(table)


def inventory_with_quantity_parquet() -> bytes:
    table = pa.table(
        {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]},
        schema=QUANTITY_ARROW,
    )

    return parquet_of(table)


def inventory_with_numeric_name_parquet() -> bytes:
    table = pa.table({"id": [1, 2], "name": [3, 4]})

    return parquet_of(table)


def parquet_of(table: pa.Table) -> bytes:
    buffer = BytesIO()
    pq.write_table(table, buffer)

    return buffer.getvalue()


def inventory_key(file_name: str = "part-0.parquet", region: str = "us") -> ObjectKey:
    return ObjectKey(BUCKET, f"lake/inventory/region={region}/{file_name}")


def put_inventory_object(
    memory: InMemoryPorts,
    file_name: str = "part-0.parquet",
    data: bytes | None = None,
    region: str = "us",
) -> ObjectVersion:
    contents = inventory_parquet() if data is None else data

    return memory.objects.put(inventory_key(file_name, region), contents)


def created_event(
    version: ObjectVersion, correlation_id: str = CORRELATION_ID
) -> ObjectEvent:
    return ObjectEvent(
        ObjectEventKind.CREATED, version.key, version, NOW, correlation_id
    )


def register_item(apply: bool, table: TableRef = INVENTORY_REF) -> ReconcileItem:
    return ReconcileItem(
        table,
        REGION_VALUES,
        ReconcileAction.REGISTER,
        REGION_DIRECTORY,
        apply,
    )


def register_item_for_region(region: str, apply: bool = True) -> ReconcileItem:
    return ReconcileItem(
        INVENTORY_REF,
        (region,),
        ReconcileAction.REGISTER,
        S3Location(BUCKET, f"lake/inventory/region={region}/"),
        apply,
    )


def daily_inventory_config(lookback_hours: int) -> CrawlioConfig:
    settings: dict[str, object] = {
        "partitionKeys": [
            {"name": "year", "segment": "year={value}"},
            {"name": "month", "segment": "month={value}"},
            {"name": "day", "segment": "day={value}"},
        ],
        "reconcile": {"lookbackHours": lookback_hours},
    }

    return parse_config(config_document(tables=[table_entry(INVENTORY, **settings)]))


def put_daily_inventory_object(
    memory: InMemoryPorts, year: str, month: str, day: str
) -> ObjectVersion:
    prefix = f"lake/inventory/year={year}/month={month}/day={day}"

    return memory.objects.put(
        ObjectKey(BUCKET, f"{prefix}/part-0.parquet"), inventory_parquet()
    )


def inventory_partition_available_id(version: ObjectVersion, row_count: int = 3) -> str:
    partition = PartitionRef(INVENTORY_REF, ("region",), REGION_VALUES)
    registered = RegisteredObject(version, RecordCount.exact(row_count))

    return PartitionAvailable(partition, REGION_DIRECTORY, (registered,), NOW).event_id
