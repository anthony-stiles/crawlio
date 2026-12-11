from collections.abc import Iterator, Mapping, Sequence

from crawlio.domain.catalog import (
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionValues,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.ports.catalog import Catalog, NotOwned


class OwnedCatalog:
    def __init__(self, catalog: Catalog, deployment: str) -> None:
        self._catalog = catalog
        self._deployment = deployment

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        return self._catalog.get_table(ref)

    def create_table(self, table: NewTable, *, change_id: str) -> None:
        self._require_owned(table)
        self._catalog.create_table(table, change_id=change_id)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str
    ) -> None:
        self._require_owned(table)
        self._catalog.update_schema(table, schema, change_id=change_id)

    def restore(self, table: CatalogTable, snapshot: str, *, change_id: str) -> None:
        self._require_owned(table)
        self._catalog.restore(table, snapshot, change_id=change_id)

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        return self._catalog.get_partitions(table, values)

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        return self._catalog.list_partitions(table)

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._require_owned(table)
        self._catalog.create_partitions(table, partitions)

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        self._require_owned(table)
        self._catalog.delete_partitions(table, values)

    def _require_owned(self, table: CatalogTable | NewTable) -> None:
        if table.owner != self._deployment:
            raise NotOwned(table.ref, table.owner, self._deployment)
