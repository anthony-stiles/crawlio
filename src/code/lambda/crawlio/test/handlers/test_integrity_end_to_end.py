from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.memory.object_store import (
    InMemoryObjectStore,
    sha256_checksum_of,
)
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import CrawlioConfig
from crawlio.domain.events import (
    Envelope,
    EventType,
    ObjectRejected,
    RejectionReason,
)
from crawlio.domain.identity import (
    ETAG_GENERATION_PREFIX,
    SHA256_GENERATION_PREFIX,
    VERSION_ID_GENERATION_PREFIX,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    TableRef,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileItem
from crawlio.domain.state import ReceiptStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.ingest import BatchResponse, SqsBatchIngest
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.plan_codec import ReconcilePlanCodec
from crawlio.handlers.reconcile import ApplyResponse, ReconcileHandlers, ScopeName
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.object_store import ObjectStore

from .runtime_fixtures import (
    BUCKET,
    CRAWLIO_VERSION,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    NOW,
    RATES,
    REGION_VALUES,
    integrity_config,
    inventory_parquet,
    inventory_partition_available_id,
    new_memory_ports,
    new_versioned_memory_ports,
    register_item,
)
from .sqs_fixtures import created_notification, sqs_event, sqs_record

REQUEST_ID = "request-1"
REGISTERED_OUTCOME = "registered"
REJECTED_OUTCOME = "rejected"
NO_FAILURES: BatchResponse = {"batchItemFailures": []}
DATA = inventory_parquet()
CHECKSUM = sha256_checksum_of(DATA)
OTHER_CHECKSUM = sha256_checksum_of(b"replacement")
PLAN_CODEC = ReconcilePlanCodec()


@dataclass(slots=True)
class LambdaContext:
    aws_request_id: str = REQUEST_ID


@dataclass(frozen=True, slots=True)
class Fate:
    published: list[EventType]
    registered: bool


REJECTED_FATE = Fate([EventType.OBJECT_REJECTED], registered=False)
REGISTERED_FATE = Fate([EventType.PARTITION_AVAILABLE], registered=True)

SHA256_CONFIGURATIONS = {
    "sha256-by-default": integrity_config("sha256"),
    "sha256-by-table": integrity_config(None, {INVENTORY: "sha256"}),
    "sha256-table-beats-default": integrity_config("etag", {INVENTORY: "sha256"}),
}
ETAG_CONFIGURATIONS = {
    "etag-unset": integrity_config(),
    "etag-by-default": integrity_config("etag"),
    "etag-by-table": integrity_config(None, {INVENTORY: "etag"}),
    "etag-table-beats-default": integrity_config("sha256", {INVENTORY: "etag"}),
}
SHA256_NOT_WIRED = pytest.mark.xfail(
    strict=True, reason="SEC-004 application: integrity sha256 not wired yet"
)
SHA256_CONFIGS = [
    pytest.param(config, id=name) for name, config in SHA256_CONFIGURATIONS.items()
]
UNWIRED_SHA256_CONFIGS = [
    pytest.param(config, id=name, marks=SHA256_NOT_WIRED)
    for name, config in SHA256_CONFIGURATIONS.items()
]
ETAG_CONFIGS = [
    pytest.param(config, id=name) for name, config in ETAG_CONFIGURATIONS.items()
]
FATE_OF_OBJECT_WITHOUT_CHECKSUM = [
    *[
        pytest.param(config, REJECTED_FATE, id=name)
        for name, config in SHA256_CONFIGURATIONS.items()
    ],
    *[
        pytest.param(config, REGISTERED_FATE, id=name)
        for name, config in ETAG_CONFIGURATIONS.items()
    ],
]
MIXED_TABLE_CONFIGS = [
    pytest.param(
        integrity_config(None, {INVENTORY: "sha256", RATES: "etag"}),
        INVENTORY,
        RATES,
        id="inventory-sha256",
    ),
    pytest.param(
        integrity_config(None, {INVENTORY: "etag", RATES: "sha256"}),
        RATES,
        INVENTORY,
        id="rates-sha256",
    ),
    pytest.param(
        integrity_config("sha256", {INVENTORY: None, RATES: "etag"}),
        INVENTORY,
        RATES,
        id="default-sha256-rates-etag",
    ),
]


def checksummed(
    version: ObjectVersion, checksum: ObjectChecksum = CHECKSUM
) -> ObjectVersion:
    return ObjectVersion(version.key, version.size, version.etag, checksum=checksum)


def drop_checksum(version: ObjectVersion) -> ObjectVersion:
    return ObjectVersion(version.key, version.size, version.etag)


def all_start_with(generations: list[str], prefix: str) -> bool:
    return bool(generations) and all(
        generation.startswith(prefix) for generation in generations
    )


IDENTITY_BY_MODE = [
    pytest.param(
        integrity_config("sha256"),
        checksummed,
        SHA256_GENERATION_PREFIX,
        id="sha256",
        marks=SHA256_NOT_WIRED,
    ),
    pytest.param(
        integrity_config("etag"),
        drop_checksum,
        ETAG_GENERATION_PREFIX,
        id="etag",
    ),
]


class ReplacingChecksumAfterFirstHead:
    def __init__(self, inner: InMemoryObjectStore, replacement: ObjectChecksum) -> None:
        self._inner = inner
        self._replacement = replacement
        self._pending = True

    def open(self, version: ObjectVersion) -> ByteSource:
        return self._inner.open(version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        described = self._inner.head(version, with_checksum)
        if with_checksum and self._pending:
            self._pending = False
            self._inner.put(version.key, DATA, self._replacement)

        return described

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        return self._inner.list_prefixes(location)

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        return self._inner.list_objects(location)


def create_tables(memory: InMemoryPorts, config: CrawlioConfig) -> None:
    for contract in ContractBuilder().build(config):
        memory.catalog.create_table(
            StorageFormats().new_table(contract, INVENTORY_SCHEMA)
        )


@dataclass(frozen=True, slots=True)
class Lake:
    memory: InMemoryPorts
    runtime: CrawlioRuntime

    @classmethod
    def over(
        cls,
        memory: InMemoryPorts,
        config: CrawlioConfig,
        objects: ObjectStore | None = None,
    ) -> Lake:
        create_tables(memory, config)
        ports = memory.ports()
        if objects is not None:
            ports = replace(ports, objects=objects)

        return cls(memory, CrawlioRuntime(config, ports, False, CRAWLIO_VERSION))

    @classmethod
    def of(cls, config: CrawlioConfig) -> Lake:
        return cls.over(new_memory_ports(), config)

    def put(
        self,
        checksum: ObjectChecksum | None = None,
        table: str = INVENTORY,
        file_name: str = "part-0.parquet",
    ) -> ObjectVersion:
        key = ObjectKey(BUCKET, f"lake/{table}/region=us/{file_name}")

        return self.memory.objects.put(key, DATA, checksum)

    def notify(self, *versions: ObjectVersion) -> BatchResponse:
        records = [
            sqs_record(f"message-{number}", created_notification(version))
            for number, version in enumerate(versions, start=1)
        ]

        return SqsBatchIngest(self.runtime).handle(sqs_event(*records))

    def planned_items(self, table: str = INVENTORY) -> tuple[ReconcileItem, ...]:
        event = {
            "database": DATABASE,
            "table": table,
            "apply": True,
            "scope": ScopeName.ALL.value,
        }
        response = ReconcileHandlers(self.runtime).plan_table(event, LambdaContext())
        uri = f"s3://{response['bucket']}/{response['key']}"

        return PLAN_CODEC.decode(self.memory.archive.get(uri))

    def apply(self, item: ReconcileItem) -> ApplyResponse:
        return ReconcileHandlers(self.runtime).apply_partition(
            item.to_dict(), LambdaContext()
        )

    def reconcile(self, table: str = INVENTORY) -> list[str]:
        return [self.apply(item)["outcome"] for item in self.planned_items(table)]

    def is_registered(self, table: str = INVENTORY) -> bool:
        ref = TableRef(DATABASE, table)
        cataloged = self.memory.catalog.get_table(ref)
        assert cataloged is not None
        partitions = self.memory.catalog.get_partitions(cataloged, [REGION_VALUES])

        return REGION_VALUES in partitions

    def published(self) -> tuple[Envelope, ...]:
        return self.memory.log.published

    def published_types(self) -> list[EventType]:
        return [envelope.type for envelope in self.published()]

    def announcement_ids(self) -> list[str]:
        return [
            envelope.id
            for envelope in self.published()
            if envelope.type is EventType.PARTITION_AVAILABLE
        ]

    def rejections(self) -> list[Envelope]:
        return [
            envelope
            for envelope in self.published()
            if envelope.type is EventType.OBJECT_REJECTED
        ]

    def committed_generations(self, table: str = INVENTORY) -> list[str]:
        receipts = self.memory.receipts.receipts_for_table(
            TableRef(DATABASE, table), ReceiptStatus.COMMITTED
        )

        return sorted(receipt.version.generation for receipt in receipts)

    def receipt_count(self, status: ReceiptStatus) -> int:
        return len(list(self.memory.receipts.receipts_for_table(INVENTORY_REF, status)))

    def fate(self) -> Fate:
        return Fate(self.published_types(), self.is_registered())


def announced_tables(lake: Lake) -> set[tuple[EventType, str]]:
    return {(envelope.type, envelope.table) for envelope in lake.published()}


class TestSha256IngestOfChecksummedObject:
    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_registers_an_object_stored_with_a_sha256_checksum(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        response = lake.notify(stored)

        assert response == NO_FAILURES
        assert lake.fate() == REGISTERED_FATE

    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_keys_the_receipt_of_the_object_by_its_sha256_generation(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        lake.notify(stored)

        assert lake.committed_generations() == [checksummed(stored).generation]

    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_announces_the_object_under_its_sha256_generation(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        lake.notify(stored)

        assert lake.announcement_ids() == [
            inventory_partition_available_id(checksummed(stored))
        ]

    @pytest.mark.parametrize("config", ETAG_CONFIGS)
    def test_ignores_the_checksum_of_an_object_when_integrity_is_etag(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        lake.notify(stored)

        assert lake.committed_generations() == [drop_checksum(stored).generation]
        assert lake.announcement_ids() == [
            inventory_partition_available_id(drop_checksum(stored))
        ]

    def test_keeps_the_version_id_generation_of_a_versioned_source(self) -> None:
        lake = Lake.over(new_versioned_memory_ports(), integrity_config("sha256"))
        stored = lake.put(CHECKSUM)

        response = lake.notify(stored)

        assert response == NO_FAILURES
        assert stored.generation.startswith(VERSION_ID_GENERATION_PREFIX)
        assert lake.committed_generations() == [stored.generation]


class TestIngestOfObjectWithoutChecksum:
    @pytest.mark.parametrize(("config", "fate"), FATE_OF_OBJECT_WITHOUT_CHECKSUM)
    def test_lets_the_integrity_mode_decide_the_fate_of_the_object(
        self, config: CrawlioConfig, fate: Fate
    ) -> None:
        lake = Lake.of(config)

        lake.notify(lake.put())

        assert lake.fate() == fate

    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_publishes_an_object_rejection_naming_the_missing_checksum(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put()

        lake.notify(stored)

        [rejection] = lake.rejections()
        expected = ObjectRejected.checksum_missing(INVENTORY_REF, stored, NOW)
        assert rejection.detail["reason"] == RejectionReason.CHECKSUM_MISSING.value
        assert rejection.table == INVENTORY
        assert rejection.id == expected.event_id

    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_acknowledges_the_record_of_the_rejected_object(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)

        response = lake.notify(lake.put())

        assert response == NO_FAILURES

    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_finalizes_the_rejected_object_without_committing_it(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)

        lake.notify(lake.put())

        assert lake.receipt_count(ReceiptStatus.REJECTED) == 1
        assert lake.receipt_count(ReceiptStatus.COMMITTED) == 0

    def test_rejects_an_object_without_a_checksum_on_a_versioned_source(self) -> None:
        lake = Lake.over(new_versioned_memory_ports(), integrity_config("sha256"))

        response = lake.notify(lake.put())

        assert response == NO_FAILURES
        assert lake.fate() == REJECTED_FATE

    @pytest.mark.parametrize(
        ("config", "rejected_table", "registered_table"), MIXED_TABLE_CONFIGS
    )
    def test_applies_the_integrity_of_each_table_on_its_own(
        self, config: CrawlioConfig, rejected_table: str, registered_table: str
    ) -> None:
        lake = Lake.of(config)
        inventory_object = lake.put(table=INVENTORY)
        rates_object = lake.put(table=RATES)

        response = lake.notify(inventory_object, rates_object)

        assert response == NO_FAILURES
        assert announced_tables(lake) == {
            (EventType.OBJECT_REJECTED, rejected_table),
            (EventType.PARTITION_AVAILABLE, registered_table),
        }
        assert not lake.is_registered(rejected_table)
        assert lake.is_registered(registered_table)


class TestIngestOfReplacementWithTheSameEtag:
    def test_registers_a_replacement_with_another_checksum_as_a_new_object_in_sha256_mode(
        self,
    ) -> None:
        lake = Lake.of(integrity_config("sha256"))
        first = lake.put(CHECKSUM)
        lake.notify(first)
        replacement = lake.put(OTHER_CHECKSUM)

        response = lake.notify(replacement)

        assert response == NO_FAILURES
        assert lake.committed_generations() == sorted(
            [
                checksummed(first).generation,
                checksummed(replacement, OTHER_CHECKSUM).generation,
            ]
        )
        assert lake.announcement_ids() == [
            inventory_partition_available_id(checksummed(first)),
            inventory_partition_available_id(checksummed(replacement, OTHER_CHECKSUM)),
        ]

    def test_deduplicates_a_replacement_with_another_checksum_in_etag_mode(
        self,
    ) -> None:
        lake = Lake.of(integrity_config("etag"))
        first = lake.put(CHECKSUM)
        lake.notify(first)
        replacement = lake.put(OTHER_CHECKSUM)

        response = lake.notify(replacement)

        assert response == NO_FAILURES
        assert lake.committed_generations() == [drop_checksum(first).generation]
        assert lake.announcement_ids() == [
            inventory_partition_available_id(drop_checksum(first))
        ]


class TestSha256Reconcile:
    @pytest.mark.parametrize("config", SHA256_CONFIGS)
    def test_plans_the_partition_of_an_object_without_a_checksum(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        lake.put()

        items = lake.planned_items()

        assert [(item.table, item.values) for item in items] == [
            (INVENTORY_REF, REGION_VALUES)
        ]

    @pytest.mark.parametrize("config", UNWIRED_SHA256_CONFIGS)
    def test_rejects_the_partition_of_an_object_without_a_checksum(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put()

        outcomes = lake.reconcile()

        [rejection] = lake.rejections()
        expected = ObjectRejected.checksum_missing(INVENTORY_REF, stored, NOW)
        assert outcomes == [REJECTED_OUTCOME]
        assert lake.fate() == REJECTED_FATE
        assert rejection.detail["reason"] == RejectionReason.CHECKSUM_MISSING.value
        assert rejection.id == expected.event_id

    @pytest.mark.parametrize("config", UNWIRED_SHA256_CONFIGS)
    def test_registers_the_partition_of_an_object_with_a_checksum(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        outcomes = lake.reconcile()

        assert outcomes == [REGISTERED_OUTCOME]
        assert lake.fate() == REGISTERED_FATE
        assert lake.announcement_ids() == [
            inventory_partition_available_id(checksummed(stored))
        ]

    @pytest.mark.parametrize("config", ETAG_CONFIGS)
    def test_registers_the_partition_of_an_object_without_a_checksum_in_etag_mode(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        lake.put()

        outcomes = lake.reconcile()

        assert outcomes == [REGISTERED_OUTCOME]
        assert lake.fate() == REGISTERED_FATE

    @pytest.mark.parametrize("config", ETAG_CONFIGS)
    def test_announces_a_checksummed_object_under_its_etag_generation_in_etag_mode(
        self, config: CrawlioConfig
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        lake.reconcile()

        assert lake.announcement_ids() == [
            inventory_partition_available_id(drop_checksum(stored))
        ]

    @SHA256_NOT_WIRED
    def test_applies_the_integrity_of_each_table_on_its_own(self) -> None:
        lake = Lake.of(integrity_config(None, {INVENTORY: "sha256", RATES: "etag"}))
        lake.put(table=INVENTORY)
        lake.put(table=RATES)

        inventory_outcomes = lake.reconcile(INVENTORY)
        rates_outcomes = lake.reconcile(RATES)

        assert inventory_outcomes == [REJECTED_OUTCOME]
        assert rates_outcomes == [REGISTERED_OUTCOME]


class TestReconcileAndNotificationIdentity:
    @pytest.mark.parametrize(("config", "identity_of", "prefix"), IDENTITY_BY_MODE)
    def test_announces_the_object_under_one_identity_when_reconcile_comes_first(
        self,
        config: CrawlioConfig,
        identity_of: Callable[[ObjectVersion], ObjectVersion],
        prefix: str,
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        outcomes = lake.reconcile()
        response = lake.notify(stored)

        assert outcomes == [REGISTERED_OUTCOME]
        assert response == NO_FAILURES
        assert set(lake.announcement_ids()) == {
            inventory_partition_available_id(identity_of(stored))
        }
        assert all_start_with(lake.committed_generations(), prefix)

    @pytest.mark.parametrize(("config", "identity_of", "prefix"), IDENTITY_BY_MODE)
    def test_announces_the_object_under_one_identity_when_the_notification_comes_first(
        self,
        config: CrawlioConfig,
        identity_of: Callable[[ObjectVersion], ObjectVersion],
        prefix: str,
    ) -> None:
        lake = Lake.of(config)
        stored = lake.put(CHECKSUM)

        response = lake.notify(stored)
        planned = lake.planned_items()
        lake.apply(register_item(apply=True))

        assert response == NO_FAILURES
        assert planned == ()
        assert set(lake.announcement_ids()) == {
            inventory_partition_available_id(identity_of(stored))
        }
        assert all_start_with(lake.committed_generations(), prefix)


class TestChecksumChangeDuringInspection:
    def test_never_registers_the_object_under_a_checksum_it_no_longer_has(
        self,
    ) -> None:
        memory = new_memory_ports()
        swapping = ReplacingChecksumAfterFirstHead(memory.objects, OTHER_CHECKSUM)
        lake = Lake.over(memory, integrity_config("sha256"), swapping)
        stale = lake.put(CHECKSUM)
        current = checksummed(stale, OTHER_CHECKSUM)

        lake.notify(stale)

        assert set(lake.announcement_ids()) <= {
            inventory_partition_available_id(current)
        }
        assert set(lake.committed_generations()) <= {current.generation}
