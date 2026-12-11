from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.identity import TableRef


class TableCache:
    def __init__(self, catalog: OwnedCatalog) -> None:
        self._catalog = catalog
        self._tables: dict[TableRef, CatalogTable | None] = {}

    def get(self, ref: TableRef) -> CatalogTable | None:
        if ref not in self._tables:
            return self.refresh(ref)

        return self._tables[ref]

    def refresh(self, ref: TableRef) -> CatalogTable | None:
        table = self._catalog.get_table(ref)
        self._tables[ref] = table

        return table

    def clear(self) -> None:
        self._tables.clear()
