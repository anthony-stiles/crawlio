import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.domain.state import ReceiptStatus
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import CrawlioRuntime

from .runtime_fixtures import (
    BUCKET,
    CORRELATION_ID,
    CUSTOMERS,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    RATES,
    bootstrapping_config,
    build_runtime,
    created_event,
    integrity_config,
    inventory_partition_available_id,
    new_memory_ports,
    new_versioned_memory_ports,
    put_inventory_object,
)

INVENTORY_LOCATION = S3Location(BUCKET, "lake/inventory/")


def integrity_by_table(runtime: CrawlioRuntime) -> dict[str, IntegrityMode]:
    return {
        contract.name: contract.integrity for contract in runtime.registry.contracts
    }


def ingest_version(
    runtime: CrawlioRuntime,
    version: ObjectVersion,
    correlation_id: str = CORRELATION_ID,
) -> IngestOutcome:
    event = created_event(version, correlation_id)

    return runtime.ingest.handle_batch([event])[event]


def committed_generations(memory: InMemoryPorts) -> list[str]:
    receipts = memory.receipts.receipts_for_table(
        INVENTORY_REF, ReceiptStatus.COMMITTED
    )

    return sorted(receipt.version.generation for receipt in receipts)


def partition_announcement_ids(memory: InMemoryPorts) -> list[str]:
    return [
        envelope.id
        for envelope in memory.log.published
        if envelope.type is EventType.PARTITION_AVAILABLE
    ]


class TestRuntimeIntegrityModes:
    def test_defaults_every_table_to_etag_when_nothing_sets_integrity(self) -> None:
        config = integrity_config(table_integrities={INVENTORY: None, RATES: None})

        runtime = build_runtime(new_memory_ports(), config)

        assert integrity_by_table(runtime) == {
            INVENTORY: IntegrityMode.ETAG,
            RATES: IntegrityMode.ETAG,
        }

    def test_gives_every_table_the_default_integrity_unless_it_overrides_it(
        self,
    ) -> None:
        config = integrity_config(
            "sha256", {INVENTORY: None, RATES: None, CUSTOMERS: None}
        )

        runtime = build_runtime(new_memory_ports(), config)

        assert integrity_by_table(runtime) == {
            INVENTORY: IntegrityMode.SHA256,
            RATES: IntegrityMode.SHA256,
            CUSTOMERS: IntegrityMode.SHA256,
        }

    @pytest.mark.parametrize(
        ("default_integrity", "table_integrity", "expected"),
        [
            ("sha256", "etag", IntegrityMode.ETAG),
            ("etag", "sha256", IntegrityMode.SHA256),
            (None, "sha256", IntegrityMode.SHA256),
        ],
    )
    def test_lets_the_table_integrity_override_the_default_integrity(
        self,
        default_integrity: str | None,
        table_integrity: str,
        expected: IntegrityMode,
    ) -> None:
        config = integrity_config(default_integrity, {INVENTORY: table_integrity})

        runtime = build_runtime(new_memory_ports(), config)

        assert integrity_by_table(runtime) == {INVENTORY: expected}

    def test_resolves_the_integrity_of_each_table_on_its_own(self) -> None:
        config = integrity_config(
            "sha256", {INVENTORY: None, RATES: "etag", CUSTOMERS: "sha256"}
        )

        runtime = build_runtime(new_memory_ports(), config)

        assert integrity_by_table(runtime) == {
            INVENTORY: IntegrityMode.SHA256,
            RATES: IntegrityMode.ETAG,
            CUSTOMERS: IntegrityMode.SHA256,
        }


class TestInMemoryObjectVersioning:
    def test_leaves_objects_unversioned_by_default(self) -> None:
        memory = new_memory_ports()

        version = put_inventory_object(memory)

        assert version.version_id is None
        assert version.generation == f"e:{version.etag}"

    def test_gives_each_object_a_version_id_generation_when_versioned(self) -> None:
        memory = new_versioned_memory_ports()

        version = put_inventory_object(memory)

        assert version.version_id is not None
        assert version.generation == f"v:{version.version_id}"

    def test_gives_an_identical_rewrite_the_same_generation_when_unversioned(
        self,
    ) -> None:
        memory = new_memory_ports()

        first = put_inventory_object(memory)
        rewrite = put_inventory_object(memory)

        assert rewrite.generation == first.generation

    def test_gives_an_identical_rewrite_a_new_generation_when_versioned(self) -> None:
        memory = new_versioned_memory_ports()

        first = put_inventory_object(memory)
        rewrite = put_inventory_object(memory)

        assert rewrite.etag == first.etag
        assert rewrite.generation != first.generation

    def test_versions_only_the_ports_that_ask_for_it(self) -> None:
        versioned = InMemoryPorts(ManualClock(NOW), versioned_objects=True)
        unversioned = InMemoryPorts(ManualClock(NOW), versioned_objects=False)

        in_versioned = put_inventory_object(versioned)
        in_unversioned = put_inventory_object(unversioned)

        assert in_versioned.generation == f"v:{in_versioned.version_id}"
        assert in_unversioned.generation == f"e:{in_unversioned.etag}"

    def test_keeps_the_objects_of_ports_with_different_versioning_apart(self) -> None:
        versioned = InMemoryPorts(ManualClock(NOW), versioned_objects=True)
        unversioned = InMemoryPorts(ManualClock(NOW), versioned_objects=False)

        stored = put_inventory_object(versioned)

        assert [
            listed.key for listed in versioned.objects.list_objects(INVENTORY_LOCATION)
        ] == [stored.key]
        assert list(unversioned.objects.list_objects(INVENTORY_LOCATION)) == []


class TestVersionedSourceIngest:
    def test_registers_a_versioned_object_under_etag_integrity(self) -> None:
        memory = new_versioned_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())

        outcome = ingest_version(runtime, put_inventory_object(memory))

        assert outcome is IngestOutcome.REGISTERED

    def test_keys_the_receipt_of_a_versioned_object_by_its_version_generation(
        self,
    ) -> None:
        memory = new_versioned_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        version = put_inventory_object(memory)

        ingest_version(runtime, version)

        assert committed_generations(memory) == [f"v:{version.version_id}"]

    def test_keys_the_receipt_of_an_unversioned_object_by_its_etag_generation(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        version = put_inventory_object(memory)

        ingest_version(runtime, version)

        assert committed_generations(memory) == [f"e:{version.etag}"]

    def test_derives_the_partition_announcement_id_from_the_version_generation(
        self,
    ) -> None:
        memory = new_versioned_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        version = put_inventory_object(memory)

        ingest_version(runtime, version)

        assert partition_announcement_ids(memory) == [
            inventory_partition_available_id(version)
        ]

    def test_derives_the_partition_announcement_id_from_the_etag_generation(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        version = put_inventory_object(memory)

        ingest_version(runtime, version)

        assert partition_announcement_ids(memory) == [
            inventory_partition_available_id(version)
        ]

    def test_announces_a_versioned_object_under_a_different_id_than_an_unversioned_one(
        self,
    ) -> None:
        versioned = new_versioned_memory_ports()
        unversioned = new_memory_ports()
        for memory in (versioned, unversioned):
            runtime = build_runtime(memory, bootstrapping_config())
            ingest_version(runtime, put_inventory_object(memory))

        assert partition_announcement_ids(versioned) != partition_announcement_ids(
            unversioned
        )

    def test_registers_two_puts_to_the_same_key_as_distinct_objects(self) -> None:
        memory = new_versioned_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        first = put_inventory_object(memory)
        rewrite = put_inventory_object(memory)

        first_outcome = ingest_version(runtime, first)
        rewrite_outcome = ingest_version(runtime, rewrite, "message-2")

        assert [first_outcome, rewrite_outcome] == [IngestOutcome.REGISTERED] * 2
        assert committed_generations(memory) == sorted(
            [first.generation, rewrite.generation]
        )
        assert len(set(partition_announcement_ids(memory))) == 2

    def test_deduplicates_an_identical_rewrite_on_an_unversioned_source(self) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        first = put_inventory_object(memory)
        rewrite = put_inventory_object(memory)

        first_outcome = ingest_version(runtime, first)
        rewrite_outcome = ingest_version(runtime, rewrite, "message-2")

        assert [first_outcome, rewrite_outcome] == [
            IngestOutcome.REGISTERED,
            IngestOutcome.DUPLICATE,
        ]
        assert committed_generations(memory) == [first.generation]
