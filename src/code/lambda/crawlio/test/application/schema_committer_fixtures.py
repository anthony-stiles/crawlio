import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime

import pytest
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import SchemaCommit, SchemaCommitter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import (
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionValues,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.events import (
    SchemaChangeCause,
    SchemaChanged,
    SchemaChangeProposed,
    SchemaQuarantined,
)
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    PartitionState,
    PartitionStatus,
    RunRecord,
    SnapshotRef,
)
from crawlio.ports.catalog import Catalog, CatalogConflict

from .application_fixtures import (
    ADDITIVE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    MANUAL,
    NOW,
    STRICT,
    Lake,
    parquet_bytes,
    resolved_changes,
)

PARTITION_VALUES = ("2026", "10", "28", "15")
FOREIGN_DEPLOYMENT = "other-prod"
STATE_WRITES = frozenset(
    {"remember_schema", "record_change", "add_change", "save_partition", "record_run"}
)

QUANTITY_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")
)
ID_AS_TEXT = Schema((Column.of("id", "string"), Column.of("name", "string")))
PRICE_SCHEMA = INVENTORY_SCHEMA.with_columns((Column.of("price", "double"),))
REGION_SCHEMA = INVENTORY_SCHEMA.with_columns((Column.of("region", "string"),))
REGION_WITH_QUANTITY = REGION_SCHEMA.with_columns((Column.of("quantity", "int"),))

POLICIES = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
]


def change_id_for(ref: TableRef, observed: Schema, version_id: str | None) -> str:
    identity = [ref.qualified_name, observed.fingerprint(), version_id or ""]
    encoded = json.dumps(identity, separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


def bootstrap_changes_of(schema: Schema) -> tuple[SchemaChange, ...]:
    return tuple(
        SchemaChange(ChangeKind.COLUMN_ADDED, column.name, None, column.type)
        for column in schema.columns
    )


def applied_bootstrap_of(schema: Schema) -> tuple[ResolvedChange, ...]:
    return tuple(
        ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
        for change in bootstrap_changes_of(schema)
    )


def change_ids_of(result: SchemaCommit) -> list[str]:
    return [
        event.change_id
        for event in result.events
        if isinstance(event, SchemaChanged | SchemaChangeProposed | SchemaQuarantined)
        and event.change_id is not None
    ]


def schema_changed_event_ids_of(result: SchemaCommit) -> list[str]:
    return [
        event.event_id for event in result.events if isinstance(event, SchemaChanged)
    ]


class SimulatedCrash(Exception):
    pass


class RecordingStateStore:
    def __init__(self, inner: InMemoryStateStore) -> None:
        self._inner = inner
        self.calls: list[str] = []
        self.change_queries: list[tuple[TableRef, ChangeStatus | None]] = []

    @property
    def writes(self) -> list[str]:
        return [call for call in self.calls if call in STATE_WRITES]

    def forget_calls(self) -> None:
        self.calls.clear()
        self.change_queries.clear()

    def remember_schema(
        self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
    ) -> None:
        self.calls.append("remember_schema")
        self._inner.remember_schema(ref, schema, first_seen, at)

    def remembered_schema(self, table: TableRef, fingerprint: str) -> Schema | None:
        self.calls.append("remembered_schema")

        return self._inner.remembered_schema(table, fingerprint)

    def record_change(self, change: ChangeRecord) -> None:
        self.calls.append("record_change")
        self._inner.record_change(change)

    def add_change(self, change: ChangeRecord) -> bool:
        self.calls.append("add_change")

        return self._inner.add_change(change)

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        self.calls.append("find_change")

        return self._inner.find_change(ref, change_id)

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        self.calls.append("changes")
        self.change_queries.append((ref, status))

        return self._inner.changes(ref, status)

    def find_partition(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionState | None:
        self.calls.append("find_partition")

        return self._inner.find_partition(ref, values)

    def save_partition(self, state: PartitionState) -> None:
        self.calls.append("save_partition")
        self._inner.save_partition(state)

    def partitions_with_status(
        self, ref: TableRef, status: PartitionStatus
    ) -> Iterator[PartitionState]:
        self.calls.append("partitions_with_status")

        return self._inner.partitions_with_status(ref, status)

    def record_run(self, run: RunRecord) -> None:
        self.calls.append("record_run")
        self._inner.record_run(run)

    def find_run(self, run_id: str) -> RunRecord | None:
        self.calls.append("find_run")

        return self._inner.find_run(run_id)


class DelegatingCatalog:
    def __init__(self, inner: Catalog) -> None:
        self._inner = inner
        self.create_attempts = 0
        self.update_attempts = 0

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        return self._inner.get_table(ref)

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        self.create_attempts += 1
        self._inner.create_table(table, change_id=change_id)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self.update_attempts += 1
        self._inner.update_schema(table, schema, change_id=change_id)

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None:
        self._inner.restore(table, snapshot, change_id=change_id)

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        return self._inner.get_partitions(table, values)

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        return self._inner.list_partitions(table)

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._inner.create_partitions(table, partitions)

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        self._inner.delete_partitions(table, values)


class CrashingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog, writes_before_crashing: bool) -> None:
        super().__init__(inner)
        self._writes_before_crashing = writes_before_crashing

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if self._writes_before_crashing:
            super().update_schema(table, schema, change_id=change_id)
        raise SimulatedCrash


class ConflictingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self.is_conflicting = True

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        if not self.is_conflicting:
            super().create_table(table, change_id=change_id)
            return
        self.create_attempts += 1
        raise CatalogConflict(table.ref)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if not self.is_conflicting:
            super().update_schema(table, schema, change_id=change_id)
            return
        self.update_attempts += 1
        raise CatalogConflict(table.ref)


class RivalWinsCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog, rival_schema: Schema | None = None) -> None:
        super().__init__(inner)
        self._rival_schema = rival_schema
        self._is_rival_pending = True

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        if not self._is_rival_pending:
            super().create_table(table, change_id=change_id)
            return
        self._is_rival_pending = False
        if self._rival_schema is None:
            super().create_table(table)
        else:
            super().create_table(replace(table, schema=self._rival_schema))
        raise CatalogConflict(table.ref)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if not self._is_rival_pending:
            super().update_schema(table, schema, change_id=change_id)
            return
        self._is_rival_pending = False
        written = schema if self._rival_schema is None else self._rival_schema
        super().update_schema(table, written)
        raise CatalogConflict(table.ref)


class Scene:
    def __init__(self, contract: TableContract) -> None:
        self.contract = contract
        self.ref = TableRef(contract.database, contract.name)
        self.lake = Lake.create()
        self.state = RecordingStateStore(self.lake.state)
        self.owned = self.lake.owned
        self.sample = self.lake.put_in_partition(
            contract, PARTITION_VALUES, "part-0.parquet", parquet_bytes({"id": [1]})
        )
        self.tables = TableCache(self.owned)
        self.committer = SchemaCommitter(
            self.owned, self.tables, self.state, self.lake.archive, self.lake.clock
        )

    def use_catalog(self, catalog: Catalog) -> None:
        self.owned = OwnedCatalog(catalog, DEPLOYMENT)
        self.start_new_invocation()

    def crash_during_update(
        self, observed: Schema, *, writes_before_crashing: bool
    ) -> None:
        self.use_catalog(CrashingCatalog(self.lake.catalog, writes_before_crashing))
        with pytest.raises(SimulatedCrash):
            self.commit(observed)
        self.use_catalog(self.lake.catalog)

    def start_new_invocation(self) -> None:
        self.tables = TableCache(self.owned)
        self.committer = SchemaCommitter(
            self.owned, self.tables, self.state, self.lake.archive, self.lake.clock
        )

    def allow_attempts(self, max_attempts: int) -> None:
        self.committer = SchemaCommitter(
            self.owned,
            self.tables,
            self.state,
            self.lake.archive,
            self.lake.clock,
            max_attempts=max_attempts,
        )

    def use_inline_limit(self, limit_bytes: int) -> None:
        self.committer = SchemaCommitter(
            self.owned,
            self.tables,
            self.state,
            self.lake.archive,
            self.lake.clock,
            inline_snapshot_limit_bytes=limit_bytes,
        )

    def create_table(
        self,
        schema: Schema = INVENTORY_SCHEMA,
        *,
        owner: str | None = DEPLOYMENT,
        parameters: Mapping[str, str] | None = None,
    ) -> CatalogTable:
        return self.lake.create_table(
            self.contract, schema, owner=owner, parameters=parameters
        )

    def table(self) -> CatalogTable | None:
        return self.lake.table(self.contract)

    def changes(self) -> list[ChangeRecord]:
        return list(self.lake.state.changes(self.ref))

    def commit(self, observed: Schema) -> SchemaCommit:
        return self.committer.commit(self.contract, observed, self.sample)

    def confirm(self, result: SchemaCommit) -> None:
        self.committer.confirm_delivered(self.ref, schema_changed_event_ids_of(result))

    def change_id(self, observed: Schema, table: CatalogTable | None) -> str:
        return change_id_for(self.ref, observed, table.version_id if table else None)

    def bootstrap_id(self, schema: Schema) -> str:
        return change_id_for(self.ref, schema, None)

    def bootstrap_event(self, schema: Schema) -> SchemaChanged:
        return SchemaChanged.bootstrap(
            self.ref, self.bootstrap_id(schema), schema, schema.fingerprint(), NOW
        )

    def bootstrap_record(
        self, schema: Schema, status: ChangeStatus = ChangeStatus.APPLYING
    ) -> ChangeRecord:
        return self.resolved_record(
            self.bootstrap_id(schema),
            status,
            applied_bootstrap_of(schema),
            schema,
            target=schema,
        )

    def schema_changed(
        self,
        change_id: str,
        changes: tuple[SchemaChange, ...],
        previous: Schema | None,
        current: Schema,
    ) -> SchemaChanged:
        if previous is None:
            return SchemaChanged(
                self.ref,
                change_id,
                changes,
                None,
                current.fingerprint(),
                NOW,
                SchemaChangeCause.BOOTSTRAP,
            )

        return SchemaChanged(
            self.ref,
            change_id,
            changes,
            previous.fingerprint(),
            current.fingerprint(),
            NOW,
            SchemaChangeCause.INGEST,
        )

    def proposal(
        self, change_id: str, changes: tuple[SchemaChange, ...]
    ) -> SchemaChangeProposed:
        return SchemaChangeProposed(
            self.ref,
            change_id,
            resolved_changes(self.contract, changes),
            self.sample,
            NOW,
        )

    def quarantine(
        self, change_id: str, changes: tuple[SchemaChange, ...]
    ) -> SchemaQuarantined:
        return SchemaQuarantined(
            self.ref,
            change_id,
            resolved_changes(self.contract, changes),
            self.sample,
            NOW,
        )

    def record(
        self,
        change_id: str,
        status: ChangeStatus,
        changes: tuple[SchemaChange, ...],
        observed: Schema,
        previous_snapshot: SnapshotRef | None = None,
        *,
        base_version_id: str | None = None,
        target: Schema | None = None,
    ) -> ChangeRecord:
        return self.resolved_record(
            change_id,
            status,
            resolved_changes(self.contract, changes),
            observed,
            previous_snapshot,
            base_version_id=base_version_id,
            target=target,
        )

    def resolved_record(
        self,
        change_id: str,
        status: ChangeStatus,
        changes: tuple[ResolvedChange, ...],
        observed: Schema,
        previous_snapshot: SnapshotRef | None = None,
        *,
        base_version_id: str | None = None,
        target: Schema | None = None,
    ) -> ChangeRecord:
        return ChangeRecord(
            change_id,
            self.ref,
            status,
            changes,
            observed.fingerprint(),
            self.sample,
            previous_snapshot,
            NOW,
            base_version_id,
            None if target is None else target.fingerprint(),
        )
