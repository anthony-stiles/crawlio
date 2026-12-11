from collections.abc import Iterator, Mapping, Sequence

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.domain.catalog import (
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionValues,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.ports.catalog import Catalog


class FaultInjectingCatalog:
    def __init__(self, inner: Catalog, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        return self._plan.run(
            PortCall.CATALOG_GET_TABLE, lambda: self._inner.get_table(ref)
        )

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        self._plan.run(
            PortCall.CATALOG_CREATE_TABLE,
            lambda: self._inner.create_table(table, change_id=change_id),
        )

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self._plan.run(
            PortCall.CATALOG_UPDATE_SCHEMA,
            lambda: self._inner.update_schema(table, schema, change_id=change_id),
        )

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None:
        self._plan.run(
            PortCall.CATALOG_RESTORE,
            lambda: self._inner.restore(table, snapshot, change_id=change_id),
        )

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        return self._plan.run(
            PortCall.CATALOG_GET_PARTITIONS,
            lambda: self._inner.get_partitions(table, values),
        )

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        return self._plan.run(
            PortCall.CATALOG_LIST_PARTITIONS,
            lambda: self._inner.list_partitions(table),
        )

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._plan.run(
            PortCall.CATALOG_CREATE_PARTITIONS,
            lambda: self._inner.create_partitions(table, partitions),
        )

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        self._plan.run(
            PortCall.CATALOG_DELETE_PARTITIONS,
            lambda: self._inner.delete_partitions(table, values),
        )
