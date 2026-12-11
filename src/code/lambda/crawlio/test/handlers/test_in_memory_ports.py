from datetime import timedelta, timezone

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.adapters.memory.object_store import InMemoryObjectStore
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.adapters.memory.table_versions import InMemoryTableVersions
from crawlio.application.ingest_work import IngestOutcome
from crawlio.config.registry import ResolutionKind
from crawlio.domain.events import EventType
from crawlio.domain.layout import S3Location
from crawlio.domain.state import ClaimStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.handlers.ingest import BatchResponse, SqsBatchIngest
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION, InMemoryPorts
from crawlio.handlers.runtime import CrawlioRuntime, RuntimePorts
from crawlio.ports.archive import ArchivedObjectNotFound

from .runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BUCKET,
    BUS_NAME,
    DATABASE,
    DEPLOYMENT,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    NOW,
    OTHER_BUS_NAME,
    REGION_DIRECTORY,
    bootstrapping_config,
    created_event,
    event_bus_config,
    event_bus_sink,
    inventory_config,
    inventory_key,
    log_sink_config,
    new_memory_ports,
    new_versioned_memory_ports,
    put_inventory_object,
)
from .sqs_fixtures import created_notification, sqs_event, sqs_record

ADAPTER_TYPES: tuple[tuple[str, type[object]], ...] = (
    ("clock", ManualClock),
    ("catalog", InMemoryCatalog),
    ("objects", InMemoryObjectStore),
    ("state", InMemoryStateStore),
    ("receipts", InMemoryReceiptStore),
    ("archive", InMemoryArchive),
    ("table_versions", InMemoryTableVersions),
    ("log", RecordingSink),
)
BUNDLED_ADAPTERS = (
    "catalog",
    "objects",
    "state",
    "receipts",
    "archive",
    "table_versions",
    "clock",
)
AUDIT_ARCHIVE_LOCATION = S3Location(BUCKET, "audit-archive/")
NO_FAILURES: BatchResponse = {"batchItemFailures": []}
NOW_IN_EASTERN_TIME = NOW.astimezone(timezone(timedelta(hours=-5)))
EVERY_OBJECT_STORE_MODE = pytest.mark.parametrize(
    "versioned_objects", [False, True], ids=["unversioned", "versioned"]
)


class TestInMemoryPortsAdapters:
    @pytest.mark.parametrize(("name", "adapter_type"), ADAPTER_TYPES)
    def test_exposes_a_typed_in_memory_adapter(
        self, name: str, adapter_type: type[object]
    ) -> None:
        memory = new_memory_ports()

        adapter = getattr(memory, name)

        assert isinstance(adapter, adapter_type)

    def test_uses_the_clock_it_is_given(self) -> None:
        clock = ManualClock(NOW)

        memory = InMemoryPorts(clock)

        assert memory.clock is clock

    def test_names_the_log_recorder_log(self) -> None:
        memory = new_memory_ports()

        assert memory.log.name == "log"

    def test_starts_with_nothing_recorded(self) -> None:
        memory = new_memory_ports()

        assert memory.log.published == ()
        assert memory.bus(BUS_NAME).published == ()

    def test_stamps_table_versions_with_the_shared_clock(self) -> None:
        memory = new_memory_ports()
        first = memory.table_versions.add(INVENTORY_REF, "snapshot-1")
        memory.clock.advance(timedelta(hours=1))

        second = memory.table_versions.add(INVENTORY_REF, "snapshot-2")

        assert first.updated_at == NOW
        assert second.updated_at == NOW + timedelta(hours=1)

    def test_expires_receipt_leases_with_the_shared_clock(self) -> None:
        memory = new_memory_ports()
        version = put_inventory_object(memory)
        lease = timedelta(minutes=5)
        first = memory.receipts.claim(version, lease)
        held = memory.receipts.claim(version, lease)
        memory.clock.advance(timedelta(minutes=6))

        expired = memory.receipts.claim(version, lease)

        assert [first.status, held.status, expired.status] == [
            ClaimStatus.ACQUIRED,
            ClaimStatus.BUSY,
            ClaimStatus.ACQUIRED,
        ]


class TestInMemoryPortsBundle:
    def test_builds_a_runtime_ports_value(self) -> None:
        memory = new_memory_ports()

        ports = memory.ports()

        assert isinstance(ports, RuntimePorts)

    @pytest.mark.parametrize("name", BUNDLED_ADAPTERS)
    def test_bundles_the_adapters_of_the_instance(self, name: str) -> None:
        memory = new_memory_ports()

        ports = memory.ports()

        assert getattr(ports, name) is getattr(memory, name)

    def test_decodes_parquet_footers_with_pyarrow(self) -> None:
        ports = new_memory_ports().ports()

        assert isinstance(ports.footer_decoder, PyArrowFooterDecoder)

    def test_resolves_the_log_sink_to_the_log_recorder(self) -> None:
        memory = new_memory_ports()
        ports = memory.ports()

        sink = ports.log_sink(log_sink_config())

        assert sink is memory.log

    def test_resolves_an_eventbridge_sink_to_the_recorder_of_its_bus(self) -> None:
        memory = new_memory_ports()
        ports = memory.ports()

        sink = ports.eventbridge_sink(event_bus_config(BUS_NAME))

        assert sink is memory.bus(BUS_NAME)


class TestInMemoryPortsSinks:
    def test_returns_the_log_recorder_for_a_log_sink(self) -> None:
        memory = new_memory_ports()

        sink = memory.log_sink(log_sink_config())

        assert sink is memory.log

    def test_returns_the_same_recorder_for_the_same_bus(self) -> None:
        memory = new_memory_ports()
        config = event_bus_config(BUS_NAME)

        first = memory.eventbridge_sink(config)
        second = memory.eventbridge_sink(config)

        assert first is second

    def test_returns_a_different_recorder_for_a_different_bus(self) -> None:
        memory = new_memory_ports()

        events = memory.eventbridge_sink(event_bus_config(BUS_NAME))
        audit = memory.eventbridge_sink(event_bus_config(OTHER_BUS_NAME))

        assert events is not audit
        assert events is not memory.log

    def test_names_each_bus_recorder_after_its_bus(self) -> None:
        memory = new_memory_ports()

        sink = memory.eventbridge_sink(event_bus_config(BUS_NAME))

        assert sink.name == f"eventbridge:{BUS_NAME}"

    def test_hands_out_the_recorder_it_created_for_a_bus_before_the_factory_runs(
        self,
    ) -> None:
        memory = new_memory_ports()
        held = memory.bus(BUS_NAME)

        sink = memory.eventbridge_sink(event_bus_config(BUS_NAME))

        assert sink is held

    def test_hands_out_the_recorder_the_factory_created_for_a_bus(self) -> None:
        memory = new_memory_ports()
        created = memory.eventbridge_sink(event_bus_config(BUS_NAME))

        held = memory.bus(BUS_NAME)

        assert held is created

    def test_keeps_the_buses_apart(self) -> None:
        memory = new_memory_ports()

        events = memory.bus(BUS_NAME)
        audit = memory.bus(OTHER_BUS_NAME)

        assert events is not audit
        assert events is not memory.log


class TestInMemoryPortsRuntime:
    def test_builds_a_runtime_for_the_config(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()

        runtime = memory.runtime(config)

        assert isinstance(runtime, CrawlioRuntime)
        assert runtime.config is config

    def test_builds_a_runtime_that_is_not_a_dry_run_by_default(self) -> None:
        runtime = new_memory_ports().runtime(inventory_config())

        assert runtime.dry_run is False

    def test_passes_the_dry_run_flag_to_the_runtime(self) -> None:
        runtime = new_memory_ports().runtime(inventory_config(), dry_run=True)

        assert runtime.dry_run is True

    def test_shares_its_archive_and_clock_with_the_runtime(self) -> None:
        memory = new_memory_ports()

        runtime = memory.runtime(inventory_config())

        assert runtime.archive is memory.archive
        assert runtime.clock is memory.clock

    def test_delivers_runtime_events_to_the_bus_recorder_it_hands_out(self) -> None:
        memory = new_memory_ports()
        bus = memory.bus(BUS_NAME)
        runtime = memory.runtime(bootstrapping_config([event_bus_sink()]))

        runtime.ingest.handle_batch([created_event(put_inventory_object(memory))])

        assert [
            (envelope.type, envelope.deployment, envelope.table)
            for envelope in bus.published
        ] == [
            (event_type, DEPLOYMENT, INVENTORY) for event_type in BOOTSTRAP_EVENT_TYPES
        ]
        assert memory.log.published == ()

    def test_stamps_events_with_the_test_version_unless_told_otherwise(self) -> None:
        memory = new_memory_ports()
        runtime = memory.runtime(bootstrapping_config())

        runtime.ingest.handle_batch([created_event(put_inventory_object(memory))])

        assert [
            (envelope.type, envelope.crawlio_version)
            for envelope in memory.log.published
        ] == [(event_type, "0.0.0-test") for event_type in BOOTSTRAP_EVENT_TYPES]

    def test_stamps_events_with_the_version_it_is_given(self) -> None:
        memory = new_memory_ports()
        runtime = memory.runtime(bootstrapping_config(), crawlio_version="9.8.7")

        runtime.ingest.handle_batch([created_event(put_inventory_object(memory))])

        assert [
            (envelope.type, envelope.crawlio_version)
            for envelope in memory.log.published
        ] == [(event_type, "9.8.7") for event_type in BOOTSTRAP_EVENT_TYPES]

    def test_reads_the_objects_it_stores_through_the_runtime(self) -> None:
        memory = new_memory_ports()
        runtime = memory.runtime(inventory_config())
        put_inventory_object(memory)

        explanation = runtime.explainer.explain(inventory_key())

        assert explanation.resolution is ResolutionKind.LOCATED
        assert explanation.observed == INVENTORY_SCHEMA

    def test_builds_an_independent_runtime_on_every_call(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()

        first = memory.runtime(config)
        second = memory.runtime(config)

        assert first is not second
        assert first.ingest is not second.ingest
        assert first.repair is not second.repair
        assert first.explainer is not second.explainer
        assert first.pruner is not second.pruner

    def test_gives_each_runtime_its_own_dry_run_flag(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()

        live = memory.runtime(config)
        dry = memory.runtime(config, dry_run=True)

        assert (live.dry_run, dry.dry_run) == (False, True)

    def test_gives_each_runtime_its_own_version_stamp(self) -> None:
        memory = new_memory_ports()
        config = bootstrapping_config()
        first = memory.runtime(config, crawlio_version="1.0.0")
        second = memory.runtime(config, crawlio_version="2.0.0")
        first_event = created_event(put_inventory_object(memory, region="us"))
        second_event = created_event(put_inventory_object(memory, region="eu"))

        first.ingest.handle_batch([first_event])
        second.ingest.handle_batch([second_event])

        assert [
            (envelope.type, envelope.crawlio_version)
            for envelope in memory.log.published
        ] == [
            (EventType.SCHEMA_CHANGED, "1.0.0"),
            (EventType.PARTITION_AVAILABLE, "1.0.0"),
            (EventType.PARTITION_AVAILABLE, "2.0.0"),
        ]

    def test_shares_its_adapters_between_the_runtimes_it_builds(self) -> None:
        memory = new_memory_ports()
        config = bootstrapping_config()
        event = created_event(put_inventory_object(memory))
        first = memory.runtime(config)
        second = memory.runtime(config)
        first.ingest.handle_batch([event])

        outcomes = second.ingest.handle_batch([event])

        assert outcomes == {event: IngestOutcome.DUPLICATE}
        assert [envelope.type for envelope in memory.log.published] == (
            BOOTSTRAP_EVENT_TYPES
        )

    def test_keeps_the_table_of_one_runtime_visible_to_the_other(self) -> None:
        memory = new_memory_ports()
        config = bootstrapping_config()
        first = memory.runtime(config)
        second = memory.runtime(config)
        first.ingest.handle_batch([created_event(put_inventory_object(memory))])

        explanation = second.explainer.explain(inventory_key())

        assert explanation.table == INVENTORY_REF
        assert explanation.owned is True

    def test_prunes_through_the_runtime_into_the_archive_location_it_was_given(
        self,
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), AUDIT_ARCHIVE_LOCATION)
        runtime = memory.runtime(inventory_config())
        oldest = memory.table_versions.add(INVENTORY_REF, "snapshot-1")
        memory.table_versions.add(INVENTORY_REF, "snapshot-2")
        memory.table_versions.add(INVENTORY_REF, "snapshot-3")

        runtime.pruner.apply(INVENTORY_REF, keep=2)

        archived = memory.archive.get(
            f"{AUDIT_ARCHIVE_LOCATION.uri}versions/{DATABASE}/{INVENTORY}/"
            f"{oldest.version_id}.json"
        )
        assert archived == b"snapshot-1"


class TestInMemoryPortsArchive:
    def test_archives_under_the_default_location(self) -> None:
        memory = new_memory_ports()

        uri = memory.archive.put("snapshot.json", b"snapshot")

        assert uri == f"{DEFAULT_ARCHIVE_LOCATION.uri}snapshot.json"
        assert memory.archive.get(uri) == b"snapshot"

    def test_archives_under_the_location_it_is_given(self) -> None:
        memory = InMemoryPorts(ManualClock(NOW), AUDIT_ARCHIVE_LOCATION)

        uri = memory.archive.put("snapshot.json", b"snapshot")

        assert uri == f"{AUDIT_ARCHIVE_LOCATION.uri}snapshot.json"

    def test_archives_at_the_bucket_root_when_the_location_has_no_prefix(self) -> None:
        memory = InMemoryPorts(ManualClock(NOW), S3Location(BUCKET, ""))

        uri = memory.archive.put("snapshot.json", b"snapshot")

        assert uri == f"s3://{BUCKET}/snapshot.json"
        assert memory.archive.get(uri) == b"snapshot"

    def test_prunes_into_the_bucket_root_when_the_location_has_no_prefix(self) -> None:
        memory = InMemoryPorts(ManualClock(NOW), S3Location(BUCKET, ""))
        runtime = memory.runtime(inventory_config())
        oldest = memory.table_versions.add(INVENTORY_REF, "snapshot-1")
        memory.table_versions.add(INVENTORY_REF, "snapshot-2")
        memory.table_versions.add(INVENTORY_REF, "snapshot-3")

        runtime.pruner.apply(INVENTORY_REF, keep=2)

        archived = memory.archive.get(
            f"s3://{BUCKET}/versions/{DATABASE}/{INVENTORY}/{oldest.version_id}.json"
        )
        assert archived == b"snapshot-1"

    def test_keeps_the_archive_of_one_instance_apart_from_another(self) -> None:
        first = new_memory_ports()
        second = new_memory_ports()
        uri = first.archive.put("snapshot.json", b"snapshot")

        with pytest.raises(ArchivedObjectNotFound):
            second.archive.get(uri)


class TestInMemoryPortsObjectTimes:
    @EVERY_OBJECT_STORE_MODE
    def test_stamps_a_put_object_with_the_clock_time_when_headed(
        self, versioned_objects: bool
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned_objects)
        version = put_inventory_object(memory)

        headed = memory.objects.head(version)

        assert headed.last_modified == NOW

    @EVERY_OBJECT_STORE_MODE
    def test_stamps_a_put_object_with_the_clock_time_when_listed(
        self, versioned_objects: bool
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned_objects)
        put_inventory_object(memory)

        listed = list(memory.objects.list_objects(REGION_DIRECTORY))

        assert [version.last_modified for version in listed] == [NOW]

    @EVERY_OBJECT_STORE_MODE
    def test_stamps_each_put_object_with_the_clock_time_of_its_put(
        self, versioned_objects: bool
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned_objects)
        first = put_inventory_object(memory, "part-0.parquet")
        memory.clock.advance(timedelta(hours=1))
        second = put_inventory_object(memory, "part-1.parquet")

        modified = [
            memory.objects.head(version).last_modified for version in (first, second)
        ]

        assert modified == [NOW, NOW + timedelta(hours=1)]

    @EVERY_OBJECT_STORE_MODE
    def test_stamps_a_put_object_with_whole_seconds_of_the_clock_time(
        self, versioned_objects: bool
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned_objects)
        memory.clock.advance(timedelta(seconds=2, milliseconds=500))
        version = put_inventory_object(memory)

        headed = memory.objects.head(version)

        assert headed.last_modified == NOW + timedelta(seconds=2)

    @EVERY_OBJECT_STORE_MODE
    def test_keeps_the_clock_time_of_an_object_ingested_through_sqs(
        self, versioned_objects: bool
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned_objects)
        version = put_inventory_object(memory)
        memory.clock.advance(timedelta(hours=1))
        record = sqs_record("message-1", created_notification(version))

        response = SqsBatchIngest(memory.runtime(bootstrapping_config())).handle(
            sqs_event(record)
        )

        listed = list(memory.objects.list_objects(REGION_DIRECTORY))
        assert response == NO_FAILURES
        assert [envelope.type for envelope in memory.log.published] == (
            BOOTSTRAP_EVENT_TYPES
        )
        assert [listed_version.last_modified for listed_version in listed] == [NOW]
        assert memory.objects.head(version).last_modified == NOW

    @EVERY_OBJECT_STORE_MODE
    def test_lists_a_replacement_with_the_clock_time_of_its_put(
        self, versioned_objects: bool
    ) -> None:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned_objects)
        put_inventory_object(memory, data=b"first")
        memory.clock.advance(timedelta(hours=1))
        put_inventory_object(memory, data=b"second")

        listed = list(memory.objects.list_objects(REGION_DIRECTORY))

        assert [version.last_modified for version in listed] == [
            NOW + timedelta(hours=1)
        ]

    def test_keeps_a_distinct_time_for_each_version_of_a_replaced_object(self) -> None:
        memory = new_versioned_memory_ports()
        first = put_inventory_object(memory, data=b"first")
        memory.clock.advance(timedelta(hours=1))
        second = put_inventory_object(memory, data=b"second")

        modified = [
            memory.objects.head(version).last_modified for version in (first, second)
        ]

        assert modified == [NOW, NOW + timedelta(hours=1)]

    @EVERY_OBJECT_STORE_MODE
    def test_stamps_a_put_object_in_utc_when_the_clock_is_in_another_time_zone(
        self, versioned_objects: bool
    ) -> None:
        clock = ManualClock(NOW_IN_EASTERN_TIME)
        memory = InMemoryPorts(clock, versioned_objects=versioned_objects)
        version = put_inventory_object(memory)
        source = memory.objects.open(version)
        source.read_range(0, 1)

        headed = memory.objects.head(version)

        assert source.last_modified == NOW
        assert source.last_modified is not None
        assert source.last_modified.utcoffset() == timedelta(0)
        assert headed.last_modified == NOW


class TestInMemoryPortsIsolation:
    @pytest.mark.parametrize(("name", "adapter_type"), ADAPTER_TYPES)
    def test_gives_every_instance_its_own_adapters(
        self, name: str, adapter_type: type[object]
    ) -> None:
        first = new_memory_ports()
        second = new_memory_ports()

        assert getattr(first, name) is not getattr(second, name)

    def test_gives_every_instance_its_own_bus_recorders(self) -> None:
        first = new_memory_ports()
        second = new_memory_ports()

        assert first.bus(BUS_NAME) is not second.bus(BUS_NAME)

    def test_keeps_the_events_of_one_instance_out_of_another(self) -> None:
        first = new_memory_ports()
        second = new_memory_ports()
        runtime = first.runtime(bootstrapping_config())

        runtime.ingest.handle_batch([created_event(put_inventory_object(first))])

        assert [envelope.type for envelope in first.log.published] == (
            BOOTSTRAP_EVENT_TYPES
        )
        assert second.log.published == ()
