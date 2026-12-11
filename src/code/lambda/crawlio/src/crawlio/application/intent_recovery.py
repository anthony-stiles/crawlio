from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from crawlio.application.rollback import rollback_change_id
from crawlio.application.schema_observation import (
    Observation,
    StaleAttempt,
    change_id,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import SchemaChangeCause, SchemaChanged
from crawlio.domain.evolution import SchemaChange
from crawlio.domain.hive_types import (
    ArrayType,
    HiveType,
    MapType,
    StructField,
    StructType,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.ports.state_store import StateStore


@dataclass(frozen=True, slots=True)
class _AppliedChangesReversal:
    added_paths: frozenset[str]
    previous_types: Mapping[str, HiveType]

    @classmethod
    def of(cls, applied: tuple[SchemaChange, ...]) -> _AppliedChangesReversal:
        return cls(
            frozenset(change.path for change in applied if change.catalog_type is None),
            {
                change.path: change.catalog_type
                for change in applied
                if change.catalog_type is not None
            },
        )

    def schema_before(self, current: Schema) -> Schema:
        kept = (
            column for column in current.columns if column.name not in self.added_paths
        )

        return Schema(
            tuple(
                Column(
                    column.name,
                    self._type_before(column.name, column.type),
                    column.comment,
                )
                for column in kept
            )
        )

    def _type_before(self, path: str, current: HiveType) -> HiveType:
        if path in self.previous_types:
            return self.previous_types[path]
        if isinstance(current, StructType):
            return self._struct_before(path, current)
        if isinstance(current, ArrayType):
            return ArrayType(self._type_before(f"{path}.element", current.element))
        if isinstance(current, MapType):
            return MapType(
                self._type_before(f"{path}.key", current.key),
                self._type_before(f"{path}.value", current.value),
            )

        return current

    def _struct_before(self, path: str, current: StructType) -> StructType:
        kept = (
            field
            for field in current.fields
            if f"{path}.{field.name}" not in self.added_paths
        )

        return StructType(
            tuple(
                StructField(
                    field.name, self._type_before(f"{path}.{field.name}", field.type)
                )
                for field in kept
            )
        )


def _plain_changes(record: ChangeRecord) -> tuple[SchemaChange, ...]:
    return tuple(resolved.change for resolved in record.changes)


def _evolution_cause_of(record: ChangeRecord) -> SchemaChangeCause:
    refresh_id = change_id(
        record.table,
        record.observed_fingerprint,
        record.base_version_id,
        SchemaChangeCause.REFRESH,
    )
    if record.id == refresh_id:
        return SchemaChangeCause.REFRESH

    return SchemaChangeCause.INGEST


def evolution_schema_changed(
    record: ChangeRecord,
    previous_fingerprint: str,
    fingerprint: str,
    occurred_at: datetime,
    cause: SchemaChangeCause,
) -> SchemaChanged:
    return SchemaChanged(
        table=record.table,
        change_id=record.id,
        changes=_plain_changes(record),
        previous_fingerprint=previous_fingerprint,
        fingerprint=fingerprint,
        occurred_at=occurred_at,
        cause=cause,
    )


def _bootstrap_schema_changed(
    record: ChangeRecord, fingerprint: str, occurred_at: datetime
) -> SchemaChanged:
    return SchemaChanged(
        table=record.table,
        change_id=record.id,
        changes=_plain_changes(record),
        previous_fingerprint=None,
        fingerprint=fingerprint,
        occurred_at=occurred_at,
        cause=SchemaChangeCause.BOOTSTRAP,
    )


def _is_provable(record: ChangeRecord) -> bool:
    return record.base_version_id is not None and record.target_fingerprint is not None


def is_superseded(record: ChangeRecord, fresh: CatalogTable | None) -> bool:
    return (
        fresh is not None
        and _is_provable(record)
        and fresh.version_id == record.base_version_id
        and fresh.schema.fingerprint() != record.target_fingerprint
    )


def is_outrun(record: ChangeRecord, fresh: CatalogTable | None) -> bool:
    return (
        fresh is not None
        and _is_provable(record)
        and fresh.version_id != record.base_version_id
        and fresh.schema.fingerprint() != record.target_fingerprint
    )


def _took_the_base_of(applied: ChangeRecord, intent: ChangeRecord) -> bool:
    return applied.base_version_id == intent.base_version_id


def _repeated_after(applied: ChangeRecord, intent: ChangeRecord) -> bool:
    return (
        applied.observed_fingerprint == intent.observed_fingerprint
        and _evolution_cause_of(applied) is _evolution_cause_of(intent)
        and applied.created_at > intent.created_at
    )


def _is_outlived(intent: ChangeRecord, applied: list[ChangeRecord]) -> bool:
    return _is_provable(intent) and any(
        _took_the_base_of(change, intent) or _repeated_after(change, intent)
        for change in applied
    )


class InterruptedIntents:
    def __init__(self, state: StateStore, tables: TableCache) -> None:
        self._state = state
        self._tables = tables

    def resume(
        self, observation: Observation, table: CatalogTable, now: datetime
    ) -> tuple[SchemaChanged, ...]:
        applying = self._applying_for(observation)
        if not applying:
            return ()
        fresh = self._tables.refresh(observation.ref)
        resumable = self._resumable_after_superseding(observation, applying, fresh)
        if fresh is None or fresh != table:
            raise StaleAttempt
        interrupted = self._newest(resumable)
        if interrupted is None:
            return ()
        self._remember_unless_known(observation, fresh.schema, now)

        return (self._resumed_event(interrupted, fresh, now),)

    def applying(self, ref: TableRef, cause: SchemaChangeCause) -> list[ChangeRecord]:
        applying = [
            change
            for change in self._state.changes(ref, ChangeStatus.APPLYING)
            if _evolution_cause_of(change) is cause
        ]

        return self._without_rollback_intents(ref, applying)

    def _applying_for(self, observation: Observation) -> list[ChangeRecord]:
        return [
            change
            for change in self.applying(observation.ref, observation.cause)
            if change.observed_fingerprint == observation.fingerprint
        ]

    def _without_rollback_intents(
        self, ref: TableRef, applying: list[ChangeRecord]
    ) -> list[ChangeRecord]:
        if not applying:
            return applying
        rollback_ids = {
            rollback_change_id(change) for change in self._state.changes(ref)
        }

        return [change for change in applying if change.id not in rollback_ids]

    def _resumable_after_superseding(
        self,
        observation: Observation,
        applying: list[ChangeRecord],
        fresh: CatalogTable | None,
    ) -> list[ChangeRecord]:
        applied = list(self._state.changes(observation.ref, ChangeStatus.APPLIED))
        resumable = []
        for change in applying:
            if is_superseded(change, fresh) or _is_outlived(change, applied):
                self._state.record_change(change.with_status(ChangeStatus.SUPERSEDED))
            else:
                resumable.append(change)

        return resumable

    @staticmethod
    def _newest(changes: list[ChangeRecord]) -> ChangeRecord | None:
        return max(changes, key=lambda change: change.created_at, default=None)

    def _remember_unless_known(
        self, observation: Observation, schema: Schema, now: datetime
    ) -> None:
        known = self._state.remembered_schema(observation.ref, schema.fingerprint())
        if known is not None:
            return
        self._state.remember_schema(observation.ref, schema, observation.sample, now)

    @staticmethod
    def _resumed_event(
        interrupted: ChangeRecord, table: CatalogTable, now: datetime
    ) -> SchemaChanged:
        fingerprint = table.schema.fingerprint()
        if interrupted.previous_snapshot is None:
            return _bootstrap_schema_changed(interrupted, fingerprint, now)
        reversal = _AppliedChangesReversal.of(_plain_changes(interrupted))
        previous = reversal.schema_before(table.schema)

        return evolution_schema_changed(
            interrupted,
            previous.fingerprint(),
            fingerprint,
            now,
            _evolution_cause_of(interrupted),
        )
