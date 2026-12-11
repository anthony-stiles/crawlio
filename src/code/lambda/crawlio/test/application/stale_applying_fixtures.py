from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime

import pytest
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import CrashPlan, CrashPoint, SimulatedCrash
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import SchemaCommit, SchemaCommitter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import SchemaChangeCause, SchemaChanged
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    SchemaChange,
)
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, SnapshotRef
from crawlio.ports.catalog import Catalog, CatalogConflict

from .application_fixtures import (
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    REGION_LAYOUT,
    Lake,
    parquet_bytes,
    resolved_changes,
    table_contract,
    table_ref_of,
)
from .schema_committer_fixtures import (
    QUANTITY_ADDED,
    DelegatingCatalog,
    applied_bootstrap_of,
    change_id_for,
    schema_changed_event_ids_of,
)

REGION_VALUES = ("eu",)
INVENTORY_WITH_PRICE = INVENTORY_SCHEMA.with_columns((Column.of("price", "double"),))
INVENTORY_WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)
INVENTORY_WITH_QUANTITY_AND_REGION = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("region", "string"),)
)
INVENTORY_WITH_REGION = INVENTORY_SCHEMA.with_columns((Column.of("region", "string"),))
IGNORING_COLUMN_DIFFERENCES = EvolutionPolicy.from_preset(
    EvolutionPreset.MANUAL,
    {
        ChangeKind.COLUMN_ADDED: EvolutionAction.IGNORE,
        ChangeKind.COLUMN_MISSING: EvolutionAction.IGNORE,
    },
)
OTHER_STATUSES = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status is not ChangeStatus.APPLYING
]
NEVER_REOPENED_STATUSES = (ChangeStatus.APPLIED, ChangeStatus.ROLLED_BACK)
REOPENABLE_STATUSES = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status is not ChangeStatus.APPLYING and status not in NEVER_REOPENED_STATUSES
]


def region_contract(policy: EvolutionPolicy) -> TableContract:
    return table_contract(layout=REGION_LAYOUT, evolution=policy)


class SortKeyedStateStore(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self._rows: dict[tuple[TableRef, datetime, str], ChangeRecord] = {}
        self.recorded: list[ChangeRecord] = []
        self.remembered: list[str] = []

    def seed(self, change: ChangeRecord) -> None:
        self._rows[(change.table, change.created_at, change.id)] = change

    def record_change(self, change: ChangeRecord) -> None:
        self.recorded.append(change)
        self.seed(change)

    def add_change(self, change: ChangeRecord) -> bool:
        if self.find_change(change.table, change.id) is not None:
            return False
        self.record_change(change)

        return True

    def remember_schema(
        self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
    ) -> None:
        self.remembered.append(schema.fingerprint())
        super().remember_schema(ref, schema, first_seen, at)

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        return next((row for row in self.rows(ref) if row.id == change_id), None)

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        yield from (
            row for row in self.rows(ref) if status is None or row.status is status
        )

    def rows(self, ref: TableRef) -> list[ChangeRecord]:
        keys = sorted(key for key in self._rows if key[0] == ref)

        return [self._rows[key] for key in keys]


class NewestFirstStateStore(SortKeyedStateStore):
    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        yield from reversed(list(super().changes(ref, status)))


class ReportedVersionCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog, version_id: str | None) -> None:
        super().__init__(inner)
        self._version_id = version_id

    def report(self, version_id: str | None) -> None:
        self._version_id = version_id

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        table = super().get_table(ref)
        if table is None:
            return None

        return replace(table, version_id=self._version_id)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        stored = self._inner.get_table(table.ref)
        if stored is None:
            raise CatalogConflict(table.ref)
        super().update_schema(stored, schema, change_id=change_id)


class VanishingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self.is_vanished = False

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if self.is_vanished:
            return None

        return super().get_table(ref)


class SwappableCatalog(DelegatingCatalog):
    def swap_to(self, catalog: Catalog) -> None:
        self._inner = catalog

    def drop_every_table(self) -> None:
        self.swap_to(InMemoryCatalog())


class Scene:
    def __init__(
        self, policy: EvolutionPolicy, state: SortKeyedStateStore | None = None
    ) -> None:
        self.contract = region_contract(policy)
        self.ref = table_ref_of(self.contract)
        self.lake = Lake.create()
        self.state = SortKeyedStateStore() if state is None else state
        self.sample = self.lake.put_in_partition(
            self.contract, REGION_VALUES, "part-0.parquet", parquet_bytes({"id": [1]})
        )
        self.base_catalog: Catalog = self.lake.catalog
        self.start_new_invocation()

    def use_catalog(self, catalog: Catalog) -> None:
        self.base_catalog = catalog
        self.start_new_invocation()

    def start_new_invocation(self, *crashes: CrashPoint) -> None:
        self.plan = CrashPlan(*crashes)
        faulty = FaultInjectingCatalog(self.base_catalog, self.plan)
        self.owned = OwnedCatalog(faulty, DEPLOYMENT)
        self.tables = TableCache(self.owned)
        self.committer = SchemaCommitter(
            self.owned,
            self.tables,
            FaultInjectingStateStore(self.state, self.plan),
            self.lake.archive,
            self.lake.clock,
        )

    def crash_at(
        self,
        point: CrashPoint,
        observed: Schema,
        policy: EvolutionPolicy | None = None,
    ) -> None:
        self.start_new_invocation(point)
        with pytest.raises(SimulatedCrash):
            self.commit(observed, policy)
        self.start_new_invocation()

    def create_table(self, schema: Schema = INVENTORY_SCHEMA) -> CatalogTable:
        return self.lake.create_table(self.contract, schema)

    def table(self) -> CatalogTable | None:
        return self.lake.table(self.contract)

    def commit(
        self, observed: Schema, policy: EvolutionPolicy | None = None
    ) -> SchemaCommit:
        contract = self.contract if policy is None else region_contract(policy)

        return self.committer.commit(contract, observed, self.sample)

    def confirm(self, result: SchemaCommit) -> None:
        self.committer.confirm_delivered(self.ref, schema_changed_event_ids_of(result))

    def changes(self, status: ChangeStatus | None = None) -> list[ChangeRecord]:
        return list(self.state.changes(self.ref, status))

    def change_id(self, observed: Schema, table: CatalogTable | None) -> str:
        return change_id_for(self.ref, observed, table.version_id if table else None)

    def bootstrap_id(self, schema: Schema) -> str:
        return change_id_for(self.ref, schema, None)

    def event_id_of(self, change_id: str) -> str:
        fingerprint = INVENTORY_SCHEMA.fingerprint()
        event = SchemaChanged(
            self.ref,
            change_id,
            (QUANTITY_ADDED,),
            fingerprint,
            fingerprint,
            NOW,
            SchemaChangeCause.INGEST,
        )

        return event.event_id

    def event_ids_of(self, result: SchemaCommit) -> list[str]:
        return schema_changed_event_ids_of(result)

    def record(
        self,
        change_id: str,
        observed: Schema,
        *,
        status: ChangeStatus = ChangeStatus.APPLYING,
        changes: tuple[SchemaChange, ...] = (QUANTITY_ADDED,),
        previous_snapshot: SnapshotRef | None = None,
        created_at: datetime = NOW,
        base_version_id: str | None = None,
        target: Schema | None = None,
    ) -> ChangeRecord:
        return ChangeRecord(
            change_id,
            self.ref,
            status,
            resolved_changes(self.contract, changes),
            observed.fingerprint(),
            self.sample,
            previous_snapshot,
            created_at,
            base_version_id,
            None if target is None else target.fingerprint(),
        )

    def bootstrap_record(
        self,
        schema: Schema,
        *,
        status: ChangeStatus = ChangeStatus.APPLYING,
        created_at: datetime = NOW,
        target: Schema | None = None,
    ) -> ChangeRecord:
        return ChangeRecord(
            self.bootstrap_id(schema),
            self.ref,
            status,
            applied_bootstrap_of(schema),
            schema.fingerprint(),
            self.sample,
            None,
            created_at,
            None,
            None if target is None else target.fingerprint(),
        )

    def remembered(self, schema: Schema) -> Schema | None:
        return self.state.remembered_schema(self.ref, schema.fingerprint())

    def drop_table_outside_crawlio(self) -> None:
        self.lake.catalog._tables.pop(self.ref)
        self.lake.catalog._partitions.pop(self.ref, None)

    def apply_elsewhere(self, schema: Schema) -> CatalogTable:
        table = self.lake.catalog.get_table(self.ref)
        assert table is not None
        self.lake.catalog.update_schema(table, schema)
        moved = self.lake.catalog.get_table(self.ref)
        assert moved is not None

        return moved
