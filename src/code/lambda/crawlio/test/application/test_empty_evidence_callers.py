import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.events import SchemaQuarantined
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import ADDITIVE_BOOTSTRAP, MANUAL, NOW, Lake, table_ref_of
from .empty_evidence_fixtures import (
    INVENTORY_FILE,
    OTHER_REGION_VALUES,
    POLICIES,
    POLICIES_WITHOUT_BOOTSTRAP,
    REGION_ONLY_FILE,
    REGION_ONLY_ROWS,
    REGION_VALUES,
    region_contract,
)
from .ingest_fixtures import (
    RecordingReceipts,
    ingest_service,
    partition_available,
    wrapped,
)
from .partition_repair_fixtures import Scene, counted


class TestIngestOfEmptyEvidence:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_registers_the_partition_of_an_object_without_data_columns(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        lake = Lake.create()
        before = lake.create_table(contract)
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, contract, receipts=receipts).handle_batch(
            [event]
        )

        available = partition_available(
            contract, REGION_VALUES, (version, REGION_ONLY_ROWS)
        )
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert lake.table(contract) == before
        assert lake.catalog_partition_values(contract) == {REGION_VALUES}
        assert lake.sink.published == (wrapped(lake, available, contract),)
        assert list(lake.state.changes(table_ref_of(contract))) == []
        assert receipts.statuses == {version: ReceiptStatus.COMMITTED}

    @pytest.mark.parametrize("policy", POLICIES)
    def test_announces_a_missing_table_instead_of_creating_it(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, contract, receipts=receipts).handle_batch(
            [event]
        )

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), version, NOW
        )
        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert lake.table(contract) is None
        assert lake.sink.published == (wrapped(lake, announcement, contract),)
        assert receipts.statuses == {version: ReceiptStatus.QUARANTINED}
        assert list(lake.state.changes(table_ref_of(contract))) == []


class TestIngestOfAMissingTable:
    @pytest.mark.parametrize("policy", POLICIES_WITHOUT_BOOTSTRAP)
    def test_announces_a_missing_table_for_an_object_with_data_columns(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", INVENTORY_FILE
        )
        event = lake.created(version)

        outcomes = ingest_service(lake, contract).handle_batch([event])

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), version, NOW
        )
        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert lake.table(contract) is None
        assert lake.sink.published == (wrapped(lake, announcement, contract),)

    def test_announces_each_object_of_a_batch_with_its_own_event(self) -> None:
        contract = region_contract(ADDITIVE_BOOTSTRAP)
        lake = Lake.create()
        versions = [
            lake.put_in_partition(contract, values, "part-0.parquet", REGION_ONLY_FILE)
            for values in (REGION_VALUES, OTHER_REGION_VALUES)
        ]
        events = [lake.created(version) for version in versions]

        outcomes = ingest_service(lake, contract).handle_batch(events)

        announcements = tuple(
            wrapped(
                lake, SchemaQuarantined.table_missing(table_ref_of(contract), v, NOW)
            )
            for v in versions
        )
        assert outcomes == dict.fromkeys(events, IngestOutcome.QUARANTINED)
        assert lake.sink.published == announcements
        assert announcements[0].id != announcements[1].id

    def test_registers_a_later_object_once_the_table_exists(self) -> None:
        contract = region_contract(MANUAL)
        lake = Lake.create()
        missing = lake.put_in_partition(
            contract, REGION_VALUES, "part-0.parquet", REGION_ONLY_FILE
        )
        receipts = RecordingReceipts(lake.receipts)
        service = ingest_service(lake, contract, receipts=receipts)
        service.handle_batch([lake.created(missing)])
        lake.create_table(contract)
        later = lake.put_in_partition(
            contract, REGION_VALUES, "part-1.parquet", REGION_ONLY_FILE
        )
        event = lake.created(later)

        outcomes = service.handle_batch([event])

        announcement = SchemaQuarantined.table_missing(
            table_ref_of(contract), missing, NOW
        )
        available = partition_available(
            contract, REGION_VALUES, (later, REGION_ONLY_ROWS)
        )
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert lake.catalog_partition_values(contract) == {REGION_VALUES}
        assert lake.sink.published == (
            wrapped(lake, announcement, contract),
            wrapped(lake, available, contract),
        )
        assert receipts.statuses == {
            missing: ReceiptStatus.QUARANTINED,
            later: ReceiptStatus.COMMITTED,
        }


class TestRepairOfEmptyEvidence:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_registers_the_partition_of_an_object_without_data_columns(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(region_contract(policy))
        before = scene.create_table()
        version = scene.put_data("part-0.parquet", REGION_ONLY_FILE, REGION_VALUES)

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER, REGION_VALUES))

        available = scene.available(
            counted(version, REGION_ONLY_ROWS), values=REGION_VALUES
        )
        assert outcome is RepairOutcome.REGISTERED
        assert scene.table() == before
        assert scene.catalog_locations() == {
            REGION_VALUES: scene.directory(REGION_VALUES)
        }
        assert scene.published() == (scene.envelope(available),)
        assert scene.change_statuses() == {}

    @pytest.mark.parametrize("policy", POLICIES)
    def test_announces_a_missing_table_instead_of_creating_it(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(region_contract(policy))
        version = scene.put_data("part-0.parquet", REGION_ONLY_FILE, REGION_VALUES)

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER, REGION_VALUES))

        announcement = SchemaQuarantined.table_missing(scene.ref, version, NOW)
        assert outcome is RepairOutcome.QUARANTINED
        assert scene.lake.table(scene.contract) is None
        assert scene.catalog_locations() == {}
        assert scene.published() == (scene.envelope(announcement),)
        assert scene.change_statuses() == {}

    def test_registers_the_partition_on_a_rerun_once_the_table_exists(self) -> None:
        scene = Scene(region_contract(MANUAL))
        version = scene.put_data("part-0.parquet", REGION_ONLY_FILE, REGION_VALUES)
        item = scene.item(ReconcileAction.REGISTER, REGION_VALUES)
        scene.apply(item)
        scene.create_table()

        rerun = scene.repair_publishing_to(scene.lake.sink).apply(item, "message-2")

        announcement = SchemaQuarantined.table_missing(scene.ref, version, NOW)
        available = scene.available(
            counted(version, REGION_ONLY_ROWS), values=REGION_VALUES
        )
        assert rerun is RepairOutcome.REGISTERED
        assert scene.published() == (
            scene.envelope(announcement),
            scene.envelope(available, "message-2"),
        )
