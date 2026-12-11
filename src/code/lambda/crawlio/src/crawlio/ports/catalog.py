from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    CatalogError,
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionValues,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema


def require_change_id(change_id: str | None) -> None:
    if change_id is not None and not change_id.strip():
        raise CatalogError("change id must not be blank")


def parameters_with_change_id(
    parameters: Mapping[str, str], change_id: str | None
) -> Mapping[str, str]:
    if change_id is None:
        return parameters

    return {**parameters, CHANGE_ID_PARAMETER: change_id}


class CatalogConflict(Exception):
    def __init__(self, ref: TableRef) -> None:
        super().__init__(
            f"table {ref.qualified_name} was created, changed or removed concurrently"
        )
        self.ref = ref


class NotOwned(Exception):
    def __init__(self, ref: TableRef, owner: str | None, deployment: str) -> None:
        super().__init__(
            f"deployment {deployment!r} does not own table {ref.qualified_name} "
            f"(owner: {owner!r})"
        )
        self.ref = ref
        self.owner = owner
        self.deployment = deployment


@dataclass(frozen=True, slots=True)
class PartitionFailure:
    values: PartitionValues
    error_code: str
    message: str

    def describe(self) -> str:
        return f"{'/'.join(self.values)} ({self.error_code})"


class PartitionBatchFailed(Exception):
    def __init__(self, ref: TableRef, failures: tuple[PartitionFailure, ...]) -> None:
        failed = ", ".join(failure.describe() for failure in failures)
        super().__init__(
            f"table {ref.qualified_name} failed to write partitions {failed}"
        )
        self.ref = ref
        self.failures = failures


class Catalog(Protocol):
    def get_table(self, ref: TableRef) -> CatalogTable | None: ...

    def create_table(
        self, table: NewTable, *, change_id: str | None = None
    ) -> None: ...

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None: ...

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None: ...

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]: ...

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]: ...

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None: ...

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None: ...
