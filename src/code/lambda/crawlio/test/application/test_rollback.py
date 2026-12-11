from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.rollback import (
    RollbackError,
    RollbackPlan,
    RollbackService,
    rollback_change_id,
)
from crawlio.domain.catalog import CatalogTable, CorruptSnapshot
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import (
    EvolutionAction,
    ResolutionMode,
    ResolvedChange,
    SchemaChange,
    SchemaComparator,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ArchivedSnapshot,
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    SnapshotRef,
)
from crawlio.ports.archive import ArchivedObjectNotFound
from crawlio.ports.catalog import NotOwned

from .application_fixtures import (
    ARCHIVE_LOCATION,
    CORRELATION_ID,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    SHADOW_DATABASE,
    Lake,
    partition_key,
    table_contract,
    table_ref_of,
)
from .landing_fixtures import definition_without_stamp, parameters_without_stamp
from .rollback_fixtures import build_service

CONTRACT = table_contract()
RATES_CONTRACT = table_contract("rates")
SHADOW_CONTRACT = table_contract(database=SHADOW_DATABASE)
INVENTORY = TableRef(DATABASE, "inventory")
RATES = TableRef(DATABASE, "rates")
FOREIGN_DEPLOYMENT = "other-prod"
SIMILAR_DEPLOYMENT = f"{DEPLOYMENT}-eu"
ONE_HOUR = timedelta(hours=1)
EARLIER_CHANGE_ID = "change-9"
LATER_CHANGE_ID = "change-1"
COMPARATOR = SchemaComparator(ResolutionMode.BY_NAME)
INVENTORY_WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)
ADDED_QUANTITY = COMPARATOR.compare(INVENTORY_SCHEMA, INVENTORY_WITH_QUANTITY).changes
SAMPLE_OBJECT = ObjectVersion(
    partition_key(CONTRACT, ("2026", "10", "28", "15"), "part-0.parquet"),
    2048,
    "etag-1",
)
NON_APPLIED_STATUSES = tuple(
    status for status in ChangeStatus if status is not ChangeStatus.APPLIED
)
STATUSES_THAT_DO_NOT_BLOCK_AN_EARLIER_ROLLBACK = (
    ChangeStatus.PROPOSED,
    ChangeStatus.QUARANTINED,
    ChangeStatus.REJECTED,
    ChangeStatus.ROLLED_BACK,
)


class OperatorSession:
    def __init__(self, service: RollbackService) -> None:
        self._service = service

    def plan(self, table: TableRef, change_id: str) -> RollbackPlan:
        return self._service.plan(table, change_id)

    def apply(self, table: TableRef, change_id: str) -> RollbackPlan:
        return self._service.apply(table, change_id, CORRELATION_ID)


RollbackOperation = Callable[[OperatorSession, TableRef, str], RollbackPlan]


def plan_rollback(
    service: OperatorSession, table: TableRef, change_id: str
) -> RollbackPlan:
    return service.plan(table, change_id)


def apply_rollback(
    service: OperatorSession, table: TableRef, change_id: str
) -> RollbackPlan:
    return service.apply(table, change_id)


OPERATIONS = [
    pytest.param(plan_rollback, id="plan"),
    pytest.param(apply_rollback, id="apply"),
]


class StateUnavailable(Exception):
    pass


class ChangeRecordsThatFailOnce(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.failing = False

    def add_change(self, change: ChangeRecord) -> bool:
        if self.failing:
            self.failing = False
            raise StateUnavailable(change.id)

        return super().add_change(change)

    def record_change(self, change: ChangeRecord) -> None:
        if self.failing:
            self.failing = False
            raise StateUnavailable(change.id)
        super().record_change(change)


@dataclass(frozen=True, slots=True)
class Observed:
    table: CatalogTable | None
    inventory_changes: tuple[ChangeRecord, ...]
    rates_changes: tuple[ChangeRecord, ...]


def observe(lake: Lake) -> Observed:
    return Observed(
        lake.table(CONTRACT),
        tuple(lake.state.changes(INVENTORY)),
        tuple(lake.state.changes(RATES)),
    )


def rollback_service(lake: Lake, *contracts: TableContract) -> OperatorSession:
    configured = contracts or (CONTRACT, RATES_CONTRACT)

    return OperatorSession(build_service(lake, configured))


def current_table(lake: Lake) -> CatalogTable:
    table = lake.table(CONTRACT)
    assert table is not None

    return table


def evolve(lake: Lake, target: Schema = INVENTORY_WITH_QUANTITY) -> CatalogTable:
    before = current_table(lake)
    lake.owned.update_schema(before, target, change_id="seed-evolve")

    return before


def record_change(
    lake: Lake,
    change_id: str,
    *,
    previous_snapshot: SnapshotRef | None,
    status: ChangeStatus = ChangeStatus.APPLIED,
    changes: tuple[SchemaChange, ...] = ADDED_QUANTITY,
    table: TableRef = INVENTORY,
) -> ChangeRecord:
    record = ChangeRecord(
        id=change_id,
        table=table,
        status=status,
        changes=tuple(
            ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
            for change in changes
        ),
        observed_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
        sample_object=SAMPLE_OBJECT,
        previous_snapshot=previous_snapshot,
        created_at=lake.clock.now(),
    )
    lake.state.record_change(record)

    return record


def record_applied_change(
    lake: Lake,
    change_id: str = "change-1",
    target: Schema = INVENTORY_WITH_QUANTITY,
    status: ChangeStatus = ChangeStatus.APPLIED,
) -> ChangeRecord:
    before = evolve(lake, target)

    return record_change(
        lake,
        change_id,
        previous_snapshot=InlineSnapshot.of(before.snapshot),
        status=status,
        changes=COMPARATOR.compare(before.schema, target).changes,
    )


class TestRollbackServiceApplyWithInlineSnapshot:
    def test_restores_the_columns_the_table_had_before_the_change(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA

    def test_restores_the_whole_previous_table_definition(self) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        restored = current_table(lake)
        assert definition_without_stamp(restored) == definition_without_stamp(original)
        assert restored.change_id == rollback_change_id(change)
        assert restored.partition_keys == original.partition_keys
        assert restored.location == original.location
        assert restored.storage_format == original.storage_format
        assert parameters_without_stamp(restored.parameters) == (
            parameters_without_stamp(original.parameters)
        )
        assert restored.owner == DEPLOYMENT

    def test_the_restore_creates_a_new_catalog_version(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        evolved = current_table(lake)
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        assert current_table(lake).version_id != evolved.version_id

    def test_marks_the_change_rolled_back_and_keeps_its_other_details(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        assert lake.state.find_change(INVENTORY, change.id) == change.with_status(
            ChangeStatus.ROLLED_BACK
        )
        assert {stored.id for stored in lake.state.changes(INVENTORY)} == {
            change.id,
            rollback_change_id(change),
        }

    def test_returns_the_plan_it_applied(self) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        evolved = current_table(lake)
        service = rollback_service(lake)
        planned = service.plan(INVENTORY, change.id)

        applied = service.apply(INVENTORY, change.id)

        assert applied == planned
        assert applied.change == change
        assert applied.table == evolved
        assert applied.snapshot == original.snapshot

    def test_leaves_the_changes_of_other_tables_untouched(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        rates_change = record_change(
            lake,
            change.id,
            previous_snapshot=InlineSnapshot.of("snapshot of rates"),
            table=RATES,
        )
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        assert lake.state.find_change(RATES, change.id) == rates_change

    def test_a_rolled_back_change_cannot_be_rolled_back_again(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)
        service.apply(INVENTORY, change.id)
        after_first_rollback = observe(lake)

        with pytest.raises(RollbackError):
            service.apply(INVENTORY, change.id)

        assert observe(lake) == after_first_rollback


class TestRollbackServiceApplyWithArchivedSnapshot:
    def test_restores_the_previous_table_definition_from_the_archive(self) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT)
        evolve(lake)
        uri = lake.archive.put(
            "changes/example_db/inventory/change-1.json", original.snapshot.encode()
        )
        change = record_change(
            lake, "change-1", previous_snapshot=ArchivedSnapshot(uri)
        )
        evolved = current_table(lake)
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        restored = current_table(lake)
        assert restored.schema == INVENTORY_SCHEMA
        assert definition_without_stamp(restored) == definition_without_stamp(original)
        assert restored.change_id == rollback_change_id(change)
        assert restored.version_id != evolved.version_id
        assert lake.state.find_change(INVENTORY, change.id) == change.with_status(
            ChangeStatus.ROLLED_BACK
        )

    def test_planning_loads_the_snapshot_text_from_the_archive(self) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT)
        evolve(lake)
        uri = lake.archive.put(
            "changes/example_db/inventory/change-1.json", original.snapshot.encode()
        )
        change = record_change(
            lake, "change-1", previous_snapshot=ArchivedSnapshot(uri)
        )
        service = rollback_service(lake)

        plan = service.plan(INVENTORY, change.id)

        assert plan.snapshot == original.snapshot
        assert plan.change == change

    def test_decodes_the_archived_snapshot_as_utf8(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        evolve(lake)
        uri = lake.archive.put(
            "changes/example_db/inventory/change-1.json", "caf\u00e9 \u2603".encode()
        )
        change = record_change(
            lake, "change-1", previous_snapshot=ArchivedSnapshot(uri)
        )
        service = rollback_service(lake)

        plan = service.plan(INVENTORY, change.id)

        assert plan.snapshot == "caf\u00e9 \u2603"

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_or_fails_without_touching_anything_when_the_archive_lost_the_snapshot(
        self, operation: RollbackOperation
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        evolve(lake)
        missing_uri = ObjectKey(
            ARCHIVE_LOCATION.bucket, ARCHIVE_LOCATION.key_for("changes/gone.json")
        ).uri
        change = record_change(
            lake, "change-1", previous_snapshot=ArchivedSnapshot(missing_uri)
        )
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises((ArchivedObjectNotFound, RollbackError)):
            operation(service, INVENTORY, change.id)

        assert observe(lake) == before


class TestRollbackServicePlan:
    def test_describes_the_change_the_current_table_and_the_snapshot_to_restore(
        self,
    ) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        evolved = current_table(lake)
        service = rollback_service(lake)

        plan = service.plan(INVENTORY, change.id)

        assert plan.change == change
        assert plan.table == evolved
        assert plan.snapshot == original.snapshot

    def test_planning_changes_neither_the_catalog_nor_the_state(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        before = observe(lake)
        service = rollback_service(lake)

        service.plan(INVENTORY, change.id)

        assert observe(lake) == before

    def test_lines_list_the_change_then_each_schema_change_in_order_then_the_table_version(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(
            lake, "change-1", INVENTORY_WITH_QUANTITY_AND_PRICE
        )
        evolved = current_table(lake)
        service = rollback_service(lake)

        lines = service.plan(INVENTORY, change.id).lines()

        leading = lines[: len(change.changes) + 2]
        assert change.id in leading[0]
        assert ChangeStatus.APPLIED.value in leading[0]
        for line, resolved in zip(leading[1:-1], change.changes, strict=True):
            assert resolved.change.describe() in line
        assert evolved.version_id is not None
        assert evolved.version_id in leading[-1]
        assert all("\n" not in line for line in lines)

    def test_lines_are_the_same_for_every_plan_of_the_change_and_the_applied_plan(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)
        first = service.plan(INVENTORY, change.id).lines()

        second = service.plan(INVENTORY, change.id).lines()
        applied = service.apply(INVENTORY, change.id).lines()

        assert first == second == applied

    def test_lines_render_a_table_without_a_version_id_without_printing_none(
        self,
    ) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        versionless = replace(current_table(lake), version_id=None)

        lines = RollbackPlan(change, versionless, original.snapshot, ()).lines()

        assert lines[len(change.changes) + 1] == "current table version -"
        assert not any("None" in line for line in lines)

    def test_lines_mention_the_change_id_status_and_current_table_version(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        evolved = current_table(lake)
        service = rollback_service(lake)

        lines = service.plan(INVENTORY, change.id).lines()

        assert any(change.id in line for line in lines)
        assert any(ChangeStatus.APPLIED.value in line for line in lines)
        assert evolved.version_id is not None
        assert any(evolved.version_id in line for line in lines)

    def test_lines_describe_every_schema_change_of_the_change(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(
            lake, "change-1", INVENTORY_WITH_QUANTITY_AND_PRICE
        )
        service = rollback_service(lake)

        lines = service.plan(INVENTORY, change.id).lines()

        assert len(change.changes) == 2
        for resolved in change.changes:
            assert any(resolved.change.describe() in line for line in lines)


class TestRollbackServiceRefusals:
    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_an_unknown_change(self, operation: RollbackOperation) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        record_applied_change(lake)
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(RollbackError):
            operation(service, INVENTORY, "change-unknown")

        assert observe(lake) == before

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_a_change_that_was_recorded_for_another_table(
        self, operation: RollbackOperation
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        evolve(lake)
        record_change(
            lake,
            "change-1",
            previous_snapshot=InlineSnapshot.of("snapshot of rates"),
            table=RATES,
        )
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(RollbackError):
            operation(service, INVENTORY, "change-1")

        assert observe(lake) == before

    @pytest.mark.parametrize("operation", OPERATIONS)
    @pytest.mark.parametrize(
        "other",
        [
            pytest.param(RATES_CONTRACT, id="another-table"),
            pytest.param(SHADOW_CONTRACT, id="same-name-in-the-shadow-database"),
        ],
    )
    def test_refuses_a_change_when_asked_to_roll_it_back_through_another_existing_table(
        self, operation: RollbackOperation, other: TableContract
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        other_table = lake.create_table(other)
        change = record_applied_change(lake)
        before = observe(lake)
        service = rollback_service(lake, other)

        with pytest.raises(RollbackError):
            operation(service, table_ref_of(other), change.id)

        assert observe(lake) == before
        assert lake.table(other) == other_table

    @pytest.mark.parametrize("operation", OPERATIONS)
    @pytest.mark.parametrize("status", NON_APPLIED_STATUSES)
    def test_refuses_a_change_that_is_not_applied(
        self, operation: RollbackOperation, status: ChangeStatus
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake, status=status)
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(RollbackError):
            operation(service, INVENTORY, change.id)

        assert observe(lake) == before
        assert lake.state.find_change(INVENTORY, change.id) == change

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_an_applied_change_without_a_previous_snapshot(
        self, operation: RollbackOperation
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        evolve(lake)
        change = record_change(lake, "change-1", previous_snapshot=None)
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(RollbackError):
            operation(service, INVENTORY, change.id)

        assert observe(lake) == before

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_a_change_when_the_catalog_table_is_missing(
        self, operation: RollbackOperation
    ) -> None:
        lake = Lake.create()
        change = record_change(
            lake,
            "change-1",
            previous_snapshot=InlineSnapshot.of("snapshot of inventory"),
        )
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(RollbackError):
            operation(service, INVENTORY, change.id)

        assert observe(lake) == before
        assert lake.table(CONTRACT) is None

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_a_change_when_a_later_applied_change_exists_for_the_table(
        self, operation: RollbackOperation
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        earlier = record_applied_change(lake, EARLIER_CHANGE_ID)
        lake.clock.advance(ONE_HOUR)
        record_applied_change(lake, LATER_CHANGE_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(RollbackError):
            operation(service, INVENTORY, earlier.id)

        assert observe(lake) == before


class TestRollbackServiceChangeOrdering:
    def test_the_latest_applied_change_is_judged_by_creation_time_not_by_id(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        record_applied_change(lake, EARLIER_CHANGE_ID)
        lake.clock.advance(ONE_HOUR)
        later = record_applied_change(
            lake, LATER_CHANGE_ID, INVENTORY_WITH_QUANTITY_AND_PRICE
        )
        service = rollback_service(lake)

        service.apply(INVENTORY, later.id)

        assert current_table(lake).schema == INVENTORY_WITH_QUANTITY
        assert lake.state.find_change(INVENTORY, later.id) == later.with_status(
            ChangeStatus.ROLLED_BACK
        )

    def test_changes_can_be_rolled_back_one_after_the_other_newest_first(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        earlier = record_applied_change(lake, EARLIER_CHANGE_ID)
        lake.clock.advance(ONE_HOUR)
        later = record_applied_change(
            lake, LATER_CHANGE_ID, INVENTORY_WITH_QUANTITY_AND_PRICE
        )
        service = rollback_service(lake)

        service.apply(INVENTORY, later.id)
        service.apply(INVENTORY, earlier.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA
        assert lake.state.find_change(INVENTORY, earlier.id) == earlier.with_status(
            ChangeStatus.ROLLED_BACK
        )
        assert lake.state.find_change(INVENTORY, later.id) == later.with_status(
            ChangeStatus.ROLLED_BACK
        )

    @pytest.mark.parametrize(
        "later_status", STATUSES_THAT_DO_NOT_BLOCK_AN_EARLIER_ROLLBACK
    )
    def test_a_later_change_that_is_not_applied_does_not_block_the_rollback(
        self, later_status: ChangeStatus
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        earlier = record_applied_change(lake, EARLIER_CHANGE_ID)
        lake.clock.advance(ONE_HOUR)
        later = record_change(
            lake,
            LATER_CHANGE_ID,
            previous_snapshot=InlineSnapshot.of(current_table(lake).snapshot),
            status=later_status,
        )
        service = rollback_service(lake)

        service.apply(INVENTORY, earlier.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA
        assert lake.state.find_change(INVENTORY, later.id) == later
        assert lake.state.find_change(INVENTORY, earlier.id) == earlier.with_status(
            ChangeStatus.ROLLED_BACK
        )

    def test_an_applied_change_recorded_at_the_same_instant_is_not_a_later_change(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        first = record_applied_change(lake, EARLIER_CHANGE_ID)
        record_applied_change(lake, LATER_CHANGE_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)
        service = rollback_service(lake)

        service.apply(INVENTORY, first.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA
        assert lake.state.find_change(INVENTORY, first.id) == first.with_status(
            ChangeStatus.ROLLED_BACK
        )

    def test_a_later_applied_change_on_another_table_does_not_block_the_rollback(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        lake.clock.advance(ONE_HOUR)
        rates_change = record_change(
            lake,
            "change-2",
            previous_snapshot=InlineSnapshot.of("snapshot of rates"),
            table=RATES,
        )
        service = rollback_service(lake)

        service.apply(INVENTORY, change.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA
        assert lake.state.find_change(RATES, rates_change.id) == rates_change


class TestRollbackServiceOwnership:
    @pytest.mark.parametrize(
        "owner",
        [
            pytest.param(FOREIGN_DEPLOYMENT, id="foreign-owner"),
            pytest.param(None, id="missing-owner"),
            pytest.param(SIMILAR_DEPLOYMENT, id="owner-extending-the-deployment-name"),
        ],
    )
    def test_refuses_to_restore_a_table_the_deployment_does_not_own(
        self, owner: str | None
    ) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT, owner=owner)
        lake.catalog.update_schema(original, INVENTORY_WITH_QUANTITY)
        change = record_change(
            lake, "change-1", previous_snapshot=InlineSnapshot.of(original.snapshot)
        )
        before = observe(lake)
        service = rollback_service(lake)

        with pytest.raises(NotOwned):
            service.apply(INVENTORY, change.id)

        assert observe(lake) == before
        assert lake.state.find_change(INVENTORY, change.id) == change
        assert current_table(lake).schema == INVENTORY_WITH_QUANTITY

    def test_planning_a_table_the_deployment_does_not_own_is_a_harmless_dry_run(
        self,
    ) -> None:
        lake = Lake.create()
        original = lake.create_table(CONTRACT, owner=FOREIGN_DEPLOYMENT)
        lake.catalog.update_schema(original, INVENTORY_WITH_QUANTITY)
        change = record_change(
            lake, "change-1", previous_snapshot=InlineSnapshot.of(original.snapshot)
        )
        before = observe(lake)
        service = rollback_service(lake)

        plan = service.plan(INVENTORY, change.id)

        assert plan.snapshot == original.snapshot
        assert plan.change == change
        assert observe(lake) == before


class TestRollbackServiceFailures:
    def test_a_failing_state_write_is_recovered_by_rerunning(
        self,
    ) -> None:
        lake = Lake.create()
        state = ChangeRecordsThatFailOnce()
        lake.state = state
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)
        state.failing = True
        with pytest.raises(StateUnavailable):
            service.apply(INVENTORY, change.id)

        service.apply(INVENTORY, change.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA
        assert lake.state.find_change(INVENTORY, change.id) == change.with_status(
            ChangeStatus.ROLLED_BACK
        )

    def test_a_catalog_conflict_asks_for_a_new_plan_and_the_change_stays_applied(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        evolved = current_table(lake)
        service = rollback_service(lake)
        lake.catalog.fail_next_update_with_conflict()

        with pytest.raises(RollbackError):
            service.apply(INVENTORY, change.id)

        assert current_table(lake) == evolved
        assert lake.state.find_change(INVENTORY, change.id) == change

    def test_rerunning_after_a_catalog_conflict_completes_the_rollback(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        change = record_applied_change(lake)
        service = rollback_service(lake)
        lake.catalog.fail_next_update_with_conflict()
        with pytest.raises(RollbackError):
            service.apply(INVENTORY, change.id)

        service.apply(INVENTORY, change.id)

        assert current_table(lake).schema == INVENTORY_SCHEMA
        assert lake.state.find_change(INVENTORY, change.id) == change.with_status(
            ChangeStatus.ROLLED_BACK
        )

    def test_an_unusable_snapshot_propagates_and_the_change_stays_applied(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        evolve(lake)
        change = record_change(
            lake,
            "change-1",
            previous_snapshot=InlineSnapshot.of("this is not a table definition"),
        )
        evolved = current_table(lake)
        service = rollback_service(lake)

        with pytest.raises(CorruptSnapshot):
            service.apply(INVENTORY, change.id)

        assert current_table(lake) == evolved
        assert lake.state.find_change(INVENTORY, change.id) == change
