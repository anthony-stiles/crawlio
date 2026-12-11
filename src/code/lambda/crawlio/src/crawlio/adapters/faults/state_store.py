from collections.abc import Iterator
from datetime import datetime

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    PartitionState,
    PartitionStatus,
    RunRecord,
)
from crawlio.ports.state_store import StateStore


class FaultInjectingStateStore:
    def __init__(self, inner: StateStore, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    def remember_schema(
        self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
    ) -> None:
        self._plan.run(
            PortCall.STATE_REMEMBER_SCHEMA,
            lambda: self._inner.remember_schema(ref, schema, first_seen, at),
        )

    def remembered_schema(self, table: TableRef, fingerprint: str) -> Schema | None:
        return self._plan.run(
            PortCall.STATE_REMEMBERED_SCHEMA,
            lambda: self._inner.remembered_schema(table, fingerprint),
        )

    def record_change(self, change: ChangeRecord) -> None:
        self._plan.run(
            PortCall.STATE_RECORD_CHANGE, lambda: self._inner.record_change(change)
        )

    def add_change(self, change: ChangeRecord) -> bool:
        return self._plan.run(
            PortCall.STATE_ADD_CHANGE, lambda: self._inner.add_change(change)
        )

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        return self._plan.run(
            PortCall.STATE_FIND_CHANGE, lambda: self._inner.find_change(ref, change_id)
        )

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        return self._plan.run(
            PortCall.STATE_CHANGES, lambda: self._inner.changes(ref, status)
        )

    def find_partition(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionState | None:
        return self._plan.run(
            PortCall.STATE_FIND_PARTITION,
            lambda: self._inner.find_partition(ref, values),
        )

    def save_partition(self, state: PartitionState) -> None:
        self._plan.run(
            PortCall.STATE_SAVE_PARTITION, lambda: self._inner.save_partition(state)
        )

    def partitions_with_status(
        self, ref: TableRef, status: PartitionStatus
    ) -> Iterator[PartitionState]:
        return self._plan.run(
            PortCall.STATE_PARTITIONS_WITH_STATUS,
            lambda: self._inner.partitions_with_status(ref, status),
        )

    def record_run(self, run: RunRecord) -> None:
        self._plan.run(PortCall.STATE_RECORD_RUN, lambda: self._inner.record_run(run))

    def find_run(self, run_id: str) -> RunRecord | None:
        return self._plan.run(
            PortCall.STATE_FIND_RUN, lambda: self._inner.find_run(run_id)
        )
