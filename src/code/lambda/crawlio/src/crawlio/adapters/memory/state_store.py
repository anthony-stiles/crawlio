from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock

from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    PartitionState,
    PartitionStatus,
    RunRecord,
    StateError,
)


@dataclass(frozen=True, slots=True)
class RememberedSchema:
    schema: Schema
    first_seen: ObjectVersion
    at: datetime


def _oldest_first(change: ChangeRecord) -> tuple[datetime, str]:
    return _created_at_utc(change), change.id


def _created_at_utc(change: ChangeRecord) -> datetime:
    return change.created_at.astimezone(UTC)


def _require_same_creation_time(
    stored: ChangeRecord | None, change: ChangeRecord
) -> None:
    if stored is None or _created_at_utc(stored) == _created_at_utc(change):
        return

    raise StateError(
        f"change {change.id!r} of {change.table} was created at "
        f"{stored.created_at.isoformat()}, not {change.created_at.isoformat()}"
    )


class InMemoryStateStore:
    def __init__(self) -> None:
        self._schemas: dict[tuple[TableRef, str], RememberedSchema] = {}
        self._changes: dict[tuple[TableRef, str], ChangeRecord] = {}
        self._changes_lock = Lock()
        self._partitions: dict[tuple[TableRef, PartitionValues], PartitionState] = {}
        self._runs: dict[str, RunRecord] = {}

    def remembered_schema_record(
        self, ref: TableRef, fingerprint: str
    ) -> RememberedSchema | None:
        return self._schemas.get((ref, fingerprint))

    def remembered_schema(self, table: TableRef, fingerprint: str) -> Schema | None:
        remembered = self.remembered_schema_record(table, fingerprint)
        if remembered is None:
            return None

        return remembered.schema

    def remember_schema(
        self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
    ) -> None:
        self._schemas.setdefault(
            (ref, schema.fingerprint()), RememberedSchema(schema, first_seen, at)
        )

    def record_change(self, change: ChangeRecord) -> None:
        key = (change.table, change.id)
        with self._changes_lock:
            _require_same_creation_time(self._changes.get(key), change)
            self._changes[key] = change

    def add_change(self, change: ChangeRecord) -> bool:
        key = (change.table, change.id)
        with self._changes_lock:
            if key in self._changes:
                return False
            self._changes[key] = change

            return True

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        return self._changes.get((ref, change_id))

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        wanted = [
            change
            for change in self._snapshot_of_changes()
            if change.table == ref and (status is None or change.status is status)
        ]

        yield from sorted(wanted, key=_oldest_first)

    def _snapshot_of_changes(self) -> list[ChangeRecord]:
        with self._changes_lock:
            return list(self._changes.values())

    def find_partition(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionState | None:
        return self._partitions.get((ref, values))

    def save_partition(self, state: PartitionState) -> None:
        self._partitions[(state.partition.table, state.partition.values)] = state

    def partitions_with_status(
        self, ref: TableRef, status: PartitionStatus
    ) -> Iterator[PartitionState]:
        matching = [
            state
            for state in self._partitions.values()
            if state.partition.table == ref and state.status is status
        ]

        yield from matching

    def record_run(self, run: RunRecord) -> None:
        self._runs[run.run_id] = run

    def find_run(self, run_id: str) -> RunRecord | None:
        return self._runs.get(run_id)
