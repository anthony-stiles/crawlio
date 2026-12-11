from collections.abc import Iterator
from datetime import datetime
from typing import Protocol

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


class StateStore(Protocol):
    def remember_schema(
        self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
    ) -> None: ...

    def remembered_schema(self, table: TableRef, fingerprint: str) -> Schema | None: ...

    def record_change(self, change: ChangeRecord) -> None: ...

    def add_change(self, change: ChangeRecord) -> bool: ...

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None: ...

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]: ...

    def find_partition(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionState | None: ...

    def save_partition(self, state: PartitionState) -> None: ...

    def partitions_with_status(
        self, ref: TableRef, status: PartitionStatus
    ) -> Iterator[PartitionState]: ...

    def record_run(self, run: RunRecord) -> None: ...

    def find_run(self, run_id: str) -> RunRecord | None: ...
