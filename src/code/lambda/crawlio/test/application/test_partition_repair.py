from collections.abc import Sequence
from dataclasses import replace

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.event_sink import FailingSink
from crawlio.application.partition_repair import (
    RepairError,
    RepairOutcome,
    RepairPublishFailed,
)
from crawlio.application.schema_committer import change_id
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.events import (
    EventOrigin,
    EventType,
    ObjectRejected,
    SchemaChangeCause,
    SchemaChanged,
    SchemaChangeProposed,
    SchemaQuarantined,
)
from crawlio.domain.evolution import ChangeKind, EvolutionPolicy, SchemaChange
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import TableRef
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeStatus, PartitionState, PartitionStatus
from crawlio.ports.catalog import CatalogConflict, NotOwned

from .application_fixtures import (
    ADDITIVE,
    CORRELATION_ID,
    DATABASE,
    DEPLOYMENT,
    HOURLY_LAYOUT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    SHADOW_DATABASE,
    STRICT,
    parquet_bytes,
    resolved_changes,
    table_contract,
)
from .partition_repair_fixtures import (
    ADDITIVE_CONTRACT,
    BOOTSTRAP_CONTRACT,
    CONTRACT,
    GRACE,
    QUANTITY_ADDED,
    RUN_ID,
    TICK,
    VALUES,
    BatchSink,
    Scene,
    counted,
    inventory_file,
    quantity_file,
    uncounted,
)

SHADOW_CONTRACT = table_contract(
    evolution=MANUAL, mode=TableMode.SHADOW, database=SHADOW_DATABASE
)
EXCLUDING_CONTRACT = table_contract(evolution=MANUAL, exclude=("**/*.crc",))

CORRUPT_BYTES = b"this is certainly not a parquet file"
FOREIGN_OWNER = "other-prod"

ID_CONFLICT = SchemaChange(
    ChangeKind.TYPE_CONFLICT, "id", PrimitiveType("bigint"), PrimitiveType("string")
)
ID_AS_TEXT = Schema((Column.of("id", "string"), Column.of("name", "string")))

PARTITION_ACTIONS = [
    pytest.param(ReconcileAction.REGISTER, id="register"),
    pytest.param(ReconcileAction.MARK_EMPTY, id="mark-empty"),
    pytest.param(ReconcileAction.REMOVE, id="remove"),
]
FOREIGN_OWNERS = [
    pytest.param(FOREIGN_OWNER, id="foreign-owner"),
    pytest.param(None, id="missing-owner"),
    pytest.param(f"{DEPLOYMENT}-eu", id="owner-extending-the-deployment-name"),
]
CONTRACT_MODES = [
    pytest.param(CONTRACT, id="active"),
    pytest.param(SHADOW_CONTRACT, id="shadow"),
]
UNREADY_TABLE_POLICIES = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
]


class ConflictingCatalog(InMemoryCatalog):
    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        raise CatalogConflict(table.ref)


class TakenOverCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self._is_taken_over = False

    def take_over(self) -> None:
        self._is_taken_over = True

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._require_still_ours(table)
        super().create_partitions(table, partitions)

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        self._require_still_ours(table)
        super().delete_partitions(table, values)

    def _require_still_ours(self, table: CatalogTable) -> None:
        if self._is_taken_over:
            raise NotOwned(table.ref, FOREIGN_OWNER, DEPLOYMENT)


class TestDryRun:
    @pytest.mark.parametrize(
        "action",
        [
            *PARTITION_ACTIONS,
            pytest.param(ReconcileAction.REPORT_VIOLATION, id="violation"),
        ],
    )
    def test_changes_nothing_and_publishes_nothing(
        self, action: ReconcileAction
    ) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(action, apply=False)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.DRY_RUN
        assert scene.footprint() == before
        assert scene.published() == ()


class TestUnknownTable:
    def test_refuses_an_item_for_a_table_without_a_contract(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.put_data("part-0.parquet", inventory_file(2))
        item = ReconcileItem(
            TableRef(DATABASE, "customers"),
            VALUES,
            ReconcileAction.REGISTER,
            scene.directory(),
            True,
        )
        before = scene.footprint()

        with pytest.raises(RepairError):
            scene.apply(item)

        assert scene.footprint() == before


class TestOwnership:
    @pytest.mark.parametrize("owner", FOREIGN_OWNERS)
    @pytest.mark.parametrize("action", PARTITION_ACTIONS)
    def test_writes_and_publishes_nothing_for_a_table_owned_by_someone_else(
        self, action: ReconcileAction, owner: str | None
    ) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(action, owner=owner)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.NOT_OWNED
        assert scene.footprint() == before


class TestOwnershipLostBetweenTheCheckAndTheWrite:
    def test_reports_not_owned_and_publishes_nothing_when_the_partition_write_is_refused(
        self,
    ) -> None:
        catalog = TakenOverCatalog()
        scene = Scene.over_catalog(CONTRACT, catalog)
        item = scene.stage(ReconcileAction.REGISTER)
        catalog.take_over()
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.NOT_OWNED
        assert scene.footprint() == before

    def test_keeps_the_schema_change_applying_when_the_partition_write_is_refused(
        self,
    ) -> None:
        catalog = TakenOverCatalog()
        scene = Scene.over_catalog(ADDITIVE_CONTRACT, catalog)
        before = scene.create_table()
        scene.put_data("part-0.parquet", quantity_file(2))
        catalog.take_over()

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        changed = scene.quantity_added(before)
        assert outcome is RepairOutcome.NOT_OWNED
        assert scene.published() == ()
        assert scene.catalog_locations() == {}
        assert scene.change_statuses() == {changed.change_id: ChangeStatus.APPLYING}

    def test_keeps_the_partition_and_its_candidate_state_when_the_delete_is_refused(
        self,
    ) -> None:
        catalog = TakenOverCatalog()
        scene = Scene.over_catalog(CONTRACT, catalog)
        item = scene.stage(ReconcileAction.REMOVE)
        catalog.take_over()

        outcome = scene.apply(item)

        state = scene.partition_state()
        assert outcome is RepairOutcome.NOT_OWNED
        assert scene.published() == ()
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert state is not None
        assert state.status is PartitionStatus.EMPTY_CANDIDATE


class TestMissingTable:
    @pytest.mark.parametrize(
        "action",
        [
            pytest.param(ReconcileAction.MARK_EMPTY, id="mark-empty"),
            pytest.param(ReconcileAction.REMOVE, id="remove"),
        ],
    )
    def test_skips_removal_work_when_the_table_does_not_exist(
        self, action: ReconcileAction
    ) -> None:
        scene = Scene(CONTRACT)
        scene.mark_empty_since(NOW - GRACE - TICK)
        item = scene.item(action)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before

    def test_bootstraps_the_table_announces_it_and_registers_the_partition_when_the_contract_allows(
        self,
    ) -> None:
        scene = Scene(BOOTSTRAP_CONTRACT)
        version = scene.put_data("part-0.parquet", inventory_file(2))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        table = scene.table()
        bootstrapped = scene.bootstrap_event()
        assert outcome is RepairOutcome.REGISTERED
        assert table.schema == INVENTORY_SCHEMA
        assert table.partition_keys == HOURLY_LAYOUT.names
        assert table.owner == DEPLOYMENT
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.published() == (
            scene.envelope(bootstrapped),
            scene.envelope(scene.available(counted(version, 2))),
        )
        assert scene.change_statuses() == {bootstrapped.change_id: ChangeStatus.APPLIED}

    @pytest.mark.parametrize("policy", UNREADY_TABLE_POLICIES)
    def test_quarantines_the_partition_when_the_contract_does_not_bootstrap(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        version = scene.put_data("part-0.parquet", inventory_file(2))
        item = scene.item(ReconcileAction.REGISTER)
        before = scene.footprint()

        outcome = scene.apply(item)

        announcement = SchemaQuarantined.table_missing(scene.ref, version, NOW)
        assert outcome is RepairOutcome.QUARANTINED
        assert scene.published() == (scene.envelope(announcement),)
        assert scene.footprint() == replace(before, published=scene.published())


class TestRegisteringAPartition:
    def test_creates_the_catalog_partition_and_records_it_as_registered(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.put_data("part-0.parquet", inventory_file(2))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        registered = PartitionState.registered(
            scene.partition_ref(), scene.directory(), NOW
        )
        assert outcome is RepairOutcome.REGISTERED
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.lake.state.find_partition(scene.ref, VALUES) == registered

    def test_publishes_partition_available_from_reconcile_with_the_given_correlation_id(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        version = scene.put_data("part-0.parquet", inventory_file(2))

        scene.apply(scene.item(ReconcileAction.REGISTER), RUN_ID)

        (envelope,) = scene.published()
        assert envelope.type is EventType.PARTITION_AVAILABLE
        assert envelope.origin is EventOrigin.RECONCILE
        assert envelope.correlation_id == RUN_ID
        assert envelope == scene.envelope(scene.available(counted(version, 2)), RUN_ID)

    @pytest.mark.parametrize("contract", CONTRACT_MODES)
    def test_wraps_the_events_with_the_mode_and_database_of_the_contract(
        self, contract: TableContract
    ) -> None:
        scene = Scene(contract)
        scene.create_table()
        scene.put_data("part-0.parquet", inventory_file(2))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        stamps = {(sent.mode, sent.database) for sent in scene.published()}
        assert outcome is RepairOutcome.REGISTERED
        assert stamps == {(contract.mode, contract.database)}
        assert scene.catalog_locations() == {VALUES: scene.directory()}

    def test_inspects_the_object_with_the_greatest_key_and_leaves_the_others_unknown(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        older = scene.put_data("a.parquet", inventory_file(5))
        newest = scene.put_data("b.parquet", inventory_file(3))

        scene.apply(scene.item(ReconcileAction.REGISTER))

        assert scene.published() == (
            scene.envelope(scene.available(uncounted(older), counted(newest, 3))),
        )

    def test_lists_every_data_object_but_no_hidden_or_excluded_files(self) -> None:
        scene = Scene(EXCLUDING_CONTRACT)
        scene.create_table()
        first = scene.put_data("part-0.parquet", inventory_file(1))
        second = scene.put_data("part-1.parquet", inventory_file(2))
        scene.put_data("_SUCCESS", b"")
        scene.put_data("part-1.parquet.crc", b"checksum")

        scene.apply(scene.item(ReconcileAction.REGISTER))

        assert scene.published() == (
            scene.envelope(scene.available(uncounted(first), counted(second, 2))),
        )

    def test_ignores_an_unreadable_object_that_is_not_the_newest(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        unreadable = scene.put_data("a.parquet", CORRUPT_BYTES)
        newest = scene.put_data("b.parquet", inventory_file(3))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        assert outcome is RepairOutcome.REGISTERED
        assert scene.published() == (
            scene.envelope(scene.available(uncounted(unreadable), counted(newest, 3))),
        )

    def test_republishes_partition_available_for_a_partition_already_in_the_catalog(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        version = scene.put_data("part-0.parquet", inventory_file(2))
        item = scene.item(ReconcileAction.REGISTER)

        first = scene.apply(item)
        second = scene.apply(item)

        expected = scene.envelope(scene.available(counted(version, 2)))
        registered = PartitionState.registered(
            scene.partition_ref(), scene.directory(), NOW
        )
        assert (first, second) == (RepairOutcome.REGISTERED, RepairOutcome.REGISTERED)
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.lake.state.find_partition(scene.ref, VALUES) == registered
        assert scene.published() == (expected, expected)

    @pytest.mark.parametrize(
        "file_names",
        [
            pytest.param((), id="no-objects"),
            pytest.param(("_SUCCESS",), id="only-a-success-marker"),
            pytest.param((".staging/part-0.parquet",), id="only-hidden-files"),
        ],
    )
    def test_skips_a_directory_that_holds_no_data(
        self, file_names: tuple[str, ...]
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        for file_name in file_names:
            scene.put_data(file_name, inventory_file(1))
        item = scene.item(ReconcileAction.REGISTER)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before


class TestRegisteringWithSchemaChanges:
    def test_evolves_the_table_and_publishes_schema_changed_before_partition_available(
        self,
    ) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        before = scene.create_table()
        version = scene.put_data("part-0.parquet", quantity_file(2))
        batches = BatchSink()

        outcome = scene.repair_publishing_to(batches).apply(
            scene.item(ReconcileAction.REGISTER), CORRELATION_ID
        )

        changed = SchemaChanged(
            scene.ref,
            change_id(
                scene.ref, INVENTORY_WITH_QUANTITY.fingerprint(), before.version_id
            ),
            (QUANTITY_ADDED,),
            INVENTORY_SCHEMA.fingerprint(),
            INVENTORY_WITH_QUANTITY.fingerprint(),
            NOW,
            SchemaChangeCause.INGEST,
        )
        assert outcome is RepairOutcome.REGISTERED
        assert scene.table().schema == INVENTORY_WITH_QUANTITY
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.change_statuses() == {changed.change_id: ChangeStatus.APPLIED}
        assert batches.batches == [
            (
                scene.envelope(changed),
                scene.envelope(scene.available(counted(version, 2))),
            )
        ]

    def test_registers_the_partition_and_publishes_a_proposal_when_the_policy_only_proposes(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        before = scene.create_table()
        version = scene.put_data("part-0.parquet", quantity_file(2))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        proposal = SchemaChangeProposed(
            scene.ref,
            change_id(
                scene.ref, INVENTORY_WITH_QUANTITY.fingerprint(), before.version_id
            ),
            resolved_changes(scene.contract, (QUANTITY_ADDED,)),
            version,
            NOW,
        )
        assert outcome is RepairOutcome.REGISTERED
        assert scene.table() == before
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.published() == (
            scene.envelope(proposal),
            scene.envelope(scene.available(counted(version, 2))),
        )

    def test_holds_the_partition_back_and_publishes_the_quarantine_for_a_type_conflict(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        before = scene.create_table()
        scene.put_data("a.parquet", inventory_file(2))
        conflicting = scene.put_data(
            "b.parquet", parquet_bytes({"id": ["x"], "name": ["a"]})
        )

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        quarantined = SchemaQuarantined(
            scene.ref,
            change_id(scene.ref, ID_AS_TEXT.fingerprint(), before.version_id),
            resolved_changes(scene.contract, (ID_CONFLICT,)),
            conflicting,
            NOW,
        )
        assert outcome is RepairOutcome.QUARANTINED
        assert scene.table() == before
        assert scene.catalog_locations() == {}
        assert scene.lake.state.find_partition(scene.ref, VALUES) is None
        assert scene.published() == (scene.envelope(quarantined),)

    def test_reports_a_conflict_and_registers_nothing_when_the_catalog_keeps_changing(
        self,
    ) -> None:
        scene = Scene.over_catalog(ADDITIVE_CONTRACT, ConflictingCatalog())
        scene.create_table()
        scene.put_data("part-0.parquet", quantity_file(2))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        assert outcome is RepairOutcome.CONFLICTED
        assert scene.table().schema == INVENTORY_SCHEMA
        assert scene.catalog_locations() == {}
        assert scene.lake.state.find_partition(scene.ref, VALUES) is None
        assert scene.published() == ()


class TestRegisteringAnUnreadableObject:
    def test_rejects_the_partition_and_publishes_object_rejected_for_the_newest_object(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.put_data("a.parquet", inventory_file(2))
        corrupt = scene.put_data("b.parquet", CORRUPT_BYTES)

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        rejected = ObjectRejected(
            scene.ref, corrupt, f"{corrupt.key.key} is not a parquet file", NOW
        )
        assert outcome is RepairOutcome.REJECTED
        assert scene.catalog_locations() == {}
        assert scene.lake.state.find_partition(scene.ref, VALUES) is None
        assert scene.published() == (scene.envelope(rejected),)


class TestPublishFailure:
    def test_raises_with_the_failed_ids_and_a_retry_converges_on_the_same_event(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        version = scene.put_data("part-0.parquet", inventory_file(2))
        item = scene.item(ReconcileAction.REGISTER)
        expected = scene.envelope(scene.available(counted(version, 2)))

        with pytest.raises(RepairPublishFailed) as failure:
            scene.repair_publishing_to(FailingSink.failing_all()).apply(
                item, CORRELATION_ID
            )
        outcome = scene.apply(item)

        assert expected.id in str(failure.value)
        assert outcome is RepairOutcome.REGISTERED
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.published() == (expected,)

    def test_raises_when_only_some_of_the_envelopes_are_refused(self) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        scene.create_table()
        version = scene.put_data("part-0.parquet", quantity_file(2))
        available = scene.envelope(scene.available(counted(version, 2)))
        sink = FailingSink.failing([available.id])

        with pytest.raises(RepairPublishFailed) as failure:
            scene.repair_publishing_to(sink).apply(
                scene.item(ReconcileAction.REGISTER), CORRELATION_ID
            )

        assert available.id in str(failure.value)
        assert [sent.type for sent in sink.published] == [EventType.SCHEMA_CHANGED]
