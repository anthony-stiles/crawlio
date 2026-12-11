from datetime import timedelta

import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.partition_repair import RepairOutcome, RepairPublishFailed
from crawlio.domain.events import EventOrigin, EventType, SchemaQuarantined
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.reconcile_plan import ReconcileAction

from .application_fixtures import (
    ADDITIVE_BOOTSTRAP,
    MANUAL,
    NOW,
    UNPARTITIONED_LAYOUT,
    Lake,
    parquet_bytes,
    table_contract,
    table_ref_of,
)
from .empty_evidence_fixtures import (
    OTHER_REGION_VALUES,
    POLICIES,
    REGION_ONLY_FILE,
    REGION_ONLY_ROWS,
    REGION_VALUES,
    region_contract,
)
from .ingest_fixtures import (
    ScriptedSink,
    ingest_service,
    wrapped,
)
from .partition_repair_fixtures import OutageSink, Scene, counted

LATER = timedelta(minutes=5)
FIRST_DELIVERY = "message-1"
SECOND_DELIVERY = "message-2"
ZERO_COLUMN_FILE = parquet_bytes({})
NO_PARTITION_VALUES: tuple[str, ...] = ()


class TestIngestAnnouncesAMissingTableOncePerSample:
    def test_does_not_announce_again_when_the_object_is_redelivered(self) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        event = lake.created(version)
        service = ingest_service(lake, contract)

        first = service.handle_batch([event])
        redelivered = service.handle_batch([event])

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), version, NOW
        )
        assert first == {event: IngestOutcome.QUARANTINED}
        assert redelivered == {event: IngestOutcome.DUPLICATE}
        assert lake.sink.published == (wrapped(lake, announcement, contract),)

    def test_announces_once_for_two_notifications_of_the_object_in_one_batch(
        self,
    ) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        first = lake.created(version, FIRST_DELIVERY)
        second = lake.created(version, SECOND_DELIVERY)

        outcomes = ingest_service(lake, contract).handle_batch([first, second])

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), version, NOW
        )
        assert outcomes == {
            first: IngestOutcome.QUARANTINED,
            second: IngestOutcome.DUPLICATE,
        }
        assert lake.sink.published == (wrapped(lake, announcement, contract),)

    def test_delivers_a_refused_announcement_once_under_the_same_id_on_retry(
        self,
    ) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        event = lake.created(version)
        sink = ScriptedSink()
        sink.rejected_types.add(EventType.SCHEMA_QUARANTINED)
        service = ingest_service(lake, contract, sink=sink)
        refused = service.handle_batch([event])
        sink.recover()

        retried = service.handle_batch([event])

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), version, NOW
        )
        offered_ids = [envelope.id for batch in sink.attempts for envelope in batch]
        assert refused == {event: IngestOutcome.RETRY}
        assert retried == {event: IngestOutcome.QUARANTINED}
        assert offered_ids == [announcement.event_id] * 2
        assert sink.accepted == [wrapped(lake, announcement, contract)]


class TestRepairAnnouncesAMissingTableOncePerSample:
    def test_announces_a_single_event_for_a_partition_of_several_objects(self) -> None:
        scene = Scene(region_contract(MANUAL))
        versions = [
            scene.put_data(file_name, REGION_ONLY_FILE, REGION_VALUES)
            for file_name in ("part-0.parquet", "part-1.parquet", "part-2.parquet")
        ]

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER, REGION_VALUES))

        possible_ids = {
            SchemaQuarantined.table_missing(scene.ref, version, NOW).event_id
            for version in versions
        }
        published = scene.published()
        assert outcome is RepairOutcome.QUARANTINED
        assert [envelope.type for envelope in published] == [
            EventType.SCHEMA_QUARANTINED
        ]
        assert published[0].id in possible_ids

    def test_repeats_the_event_id_when_the_item_is_applied_again_later(self) -> None:
        scene = Scene(region_contract(MANUAL))
        version = scene.put_data("part-0.parquet", REGION_ONLY_FILE, REGION_VALUES)
        item = scene.item(ReconcileAction.REGISTER, REGION_VALUES)
        scene.apply(item, FIRST_DELIVERY)
        scene.lake.clock.advance(LATER)

        outcome = scene.apply(item, SECOND_DELIVERY)

        announcement = SchemaQuarantined.table_missing(scene.ref, version, NOW)
        published = scene.published()
        assert outcome is RepairOutcome.QUARANTINED
        assert [envelope.id for envelope in published] == [announcement.event_id] * 2
        assert [envelope.correlation_id for envelope in published] == [
            FIRST_DELIVERY,
            SECOND_DELIVERY,
        ]

    def test_redelivers_a_refused_announcement_under_the_same_id(self) -> None:
        scene = Scene(region_contract(MANUAL))
        version = scene.put_data("part-0.parquet", REGION_ONLY_FILE, REGION_VALUES)
        item = scene.item(ReconcileAction.REGISTER, REGION_VALUES)
        sink = OutageSink(frozenset({EventType.SCHEMA_QUARANTINED}))
        repair = scene.repair_publishing_to(sink)
        with pytest.raises(RepairPublishFailed) as refused:
            repair.apply(item, FIRST_DELIVERY)
        sink.recover()

        outcome = repair.apply(item, SECOND_DELIVERY)

        announcement = SchemaQuarantined.table_missing(scene.ref, version, NOW)
        offered_ids = [envelope.id for offered in sink.offered for envelope in offered]
        assert refused.value.failed_ids == {announcement.event_id}
        assert outcome is RepairOutcome.QUARANTINED
        assert offered_ids == [announcement.event_id] * 2


class TestIngestAndRepairOfTheSameMissingTable:
    def test_announce_the_same_sample_under_one_event_id(self) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        ingest_service(lake, contract).handle_batch([lake.created(version)])
        scene = Scene(contract, lake)

        scene.apply(scene.item(ReconcileAction.REGISTER, REGION_VALUES))

        published = lake.sink.published
        assert [envelope.type for envelope in published] == [
            EventType.SCHEMA_QUARANTINED
        ] * 2
        assert published[0].id == published[1].id
        assert [envelope.origin for envelope in published] == [
            EventOrigin.NOTIFICATION,
            EventOrigin.RECONCILE,
        ]

    def test_repair_registers_what_ingest_quarantined_once_the_table_exists(
        self,
    ) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        event = lake.created(version)
        service = ingest_service(lake, contract)
        service.handle_batch([event])
        lake.create_table(contract)
        redelivered = service.handle_batch([event])
        unregistered = lake.catalog_partition_values(contract)
        scene = Scene(contract, lake)

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER, REGION_VALUES))

        announcement = SchemaQuarantined.table_missing(scene.ref, version, NOW)
        available = scene.available(
            counted(version, REGION_ONLY_ROWS), values=REGION_VALUES
        )
        assert redelivered == {event: IngestOutcome.DUPLICATE}
        assert unregistered == set()
        assert outcome is RepairOutcome.REGISTERED
        assert lake.catalog_partition_values(contract) == {REGION_VALUES}
        assert lake.sink.published == (
            wrapped(lake, announcement, contract),
            scene.envelope(available),
        )


class TestIngestOfAFileWithoutColumns:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_registers_the_unpartitioned_data_of_an_existing_table_silently(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = table_contract(layout=UNPARTITIONED_LAYOUT, evolution=policy)
        lake = Lake.create()
        before = lake.create_table(contract)
        version = lake.put_in_partition(
            contract, NO_PARTITION_VALUES, "part-0.parquet", ZERO_COLUMN_FILE
        )
        event = lake.created(version)

        outcomes = ingest_service(lake, contract).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert lake.table(contract) == before
        assert lake.sink.published == ()

    def test_announces_a_missing_table_instead_of_bootstrapping_it(self) -> None:
        contract = table_contract(
            layout=UNPARTITIONED_LAYOUT, evolution=ADDITIVE_BOOTSTRAP
        )
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, NO_PARTITION_VALUES, "part-0.parquet", ZERO_COLUMN_FILE
        )
        event = lake.created(version)

        outcomes = ingest_service(lake, contract).handle_batch([event])

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), version, NOW
        )
        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert lake.table(contract) is None
        assert lake.sink.published == (wrapped(lake, announcement, contract),)


class TestIngestOfEmptyEvidenceInAnotherPartition:
    def test_registers_each_partition_of_a_batch_once_without_touching_the_table(
        self,
    ) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        before = lake.create_table(contract)
        versions = [
            lake.put_in_partition(contract, values, "part-0.parquet", REGION_ONLY_FILE)
            for values in (REGION_VALUES, OTHER_REGION_VALUES)
        ]
        events = [lake.created(version) for version in versions]

        outcomes = ingest_service(lake, contract).handle_batch(events)

        assert outcomes == dict.fromkeys(events, IngestOutcome.REGISTERED)
        assert lake.table(contract) == before
        assert lake.catalog_partition_values(contract) == {
            REGION_VALUES,
            OTHER_REGION_VALUES,
        }
        assert [envelope.type for envelope in lake.sink.published] == [
            EventType.PARTITION_AVAILABLE
        ] * 2
