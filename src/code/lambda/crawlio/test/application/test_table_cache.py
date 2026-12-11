import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.identity import TableRef

from .application_fixtures import (
    DATABASE,
    DEPLOYMENT,
    INVENTORY_WITH_QUANTITY,
    SHADOW_DATABASE,
    Lake,
    table_contract,
)

INVENTORY = TableRef(DATABASE, "inventory")
SHADOW_INVENTORY = TableRef(SHADOW_DATABASE, "inventory")
RATES = TableRef(DATABASE, "rates")
FOREIGN_DEPLOYMENT = "other-prod"


class CatalogUnavailable(Exception):
    pass


class SwitchableCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.is_reachable = True

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if not self.is_reachable:
            raise CatalogUnavailable
        return super().get_table(ref)


class TestTableCacheLoading:
    def setup_method(self) -> None:
        self.lake = Lake.create()
        self.contract = table_contract("inventory")
        self.tables = TableCache(self.lake.owned)

    def test_loads_a_table_from_the_catalog(self) -> None:
        created = self.lake.create_table(self.contract)

        loaded = self.tables.get(INVENTORY)

        assert loaded == created

    def test_serves_a_loaded_table_from_memory_when_the_catalog_changes(self) -> None:
        created = self.lake.create_table(self.contract)
        self.tables.get(INVENTORY)
        self.lake.catalog.update_schema(created, INVENTORY_WITH_QUANTITY)

        served = self.tables.get(INVENTORY)

        assert served == created
        assert self.lake.table(self.contract) != created

    def test_remembers_that_a_table_is_missing(self) -> None:
        assert self.tables.get(INVENTORY) is None
        self.lake.create_table(self.contract)

        served = self.tables.get(INVENTORY)

        assert served is None

    def test_keeps_one_entry_per_table(self) -> None:
        inventory = self.lake.create_table(self.contract)

        rates = self.tables.get(RATES)

        assert rates is None
        assert self.tables.get(INVENTORY) == inventory

    def test_keeps_tables_with_the_same_name_in_different_databases_apart(self) -> None:
        active = self.lake.create_table(self.contract)

        shadow = self.tables.get(SHADOW_INVENTORY)

        assert shadow is None
        assert self.tables.get(INVENTORY) == active

    def test_reads_tables_owned_by_other_deployments(self) -> None:
        foreign = self.lake.create_table(self.contract, owner=FOREIGN_DEPLOYMENT)

        loaded = self.tables.get(INVENTORY)

        assert loaded == foreign
        assert loaded is not None
        assert loaded.owner == FOREIGN_DEPLOYMENT


class TestTableCacheRefresh:
    def setup_method(self) -> None:
        self.lake = Lake.create()
        self.contract = table_contract("inventory")
        self.tables = TableCache(self.lake.owned)

    def test_reloads_the_table_and_replaces_the_cached_entry(self) -> None:
        created = self.lake.create_table(self.contract)
        self.tables.get(INVENTORY)
        self.lake.catalog.update_schema(created, INVENTORY_WITH_QUANTITY)

        refreshed = self.tables.refresh(INVENTORY)

        assert refreshed == self.lake.table(self.contract)
        assert refreshed is not None
        assert refreshed.schema == INVENTORY_WITH_QUANTITY
        assert self.tables.get(INVENTORY) == refreshed

    def test_finds_a_table_created_after_it_was_cached_as_missing(self) -> None:
        assert self.tables.get(INVENTORY) is None
        created = self.lake.create_table(self.contract)

        refreshed = self.tables.refresh(INVENTORY)

        assert refreshed == created
        assert self.tables.get(INVENTORY) == created

    def test_reports_a_table_that_is_still_missing(self) -> None:
        assert self.tables.get(INVENTORY) is None

        refreshed = self.tables.refresh(INVENTORY)

        assert refreshed is None
        assert self.tables.get(INVENTORY) is None

    def test_loads_a_table_that_was_never_requested(self) -> None:
        created = self.lake.create_table(self.contract)

        refreshed = self.tables.refresh(INVENTORY)

        assert refreshed == created

    def test_serves_the_refreshed_entry_from_memory_afterwards(self) -> None:
        created = self.lake.create_table(self.contract)
        self.tables.get(INVENTORY)
        self.lake.catalog.update_schema(created, INVENTORY_WITH_QUANTITY)
        refreshed = self.tables.refresh(INVENTORY)
        assert refreshed is not None
        self.lake.catalog.update_schema(refreshed, created.schema)

        served = self.tables.get(INVENTORY)

        assert served == refreshed
        assert self.lake.table(self.contract) != refreshed


class TestTableCacheCatalogFailures:
    def setup_method(self) -> None:
        self.catalog = SwitchableCatalog()
        self.lake = Lake.create()
        self.lake.catalog = self.catalog
        self.lake.owned = OwnedCatalog(self.catalog, DEPLOYMENT)
        self.contract = table_contract("inventory")
        self.tables = TableCache(self.lake.owned)

    def test_does_not_remember_a_table_as_missing_when_the_first_load_fails(
        self,
    ) -> None:
        created = self.lake.create_table(self.contract)
        self.catalog.is_reachable = False
        with pytest.raises(CatalogUnavailable):
            self.tables.get(INVENTORY)
        self.catalog.is_reachable = True

        loaded = self.tables.get(INVENTORY)

        assert loaded == created

    def test_keeps_the_cached_table_when_a_refresh_fails(self) -> None:
        created = self.lake.create_table(self.contract)
        self.tables.get(INVENTORY)
        self.lake.catalog.update_schema(created, INVENTORY_WITH_QUANTITY)
        self.catalog.is_reachable = False

        with pytest.raises(CatalogUnavailable):
            self.tables.refresh(INVENTORY)

        self.catalog.is_reachable = True
        assert self.tables.get(INVENTORY) == created


class TestTableCacheClear:
    def setup_method(self) -> None:
        self.lake = Lake.create()
        self.contract = table_contract("inventory")
        self.tables = TableCache(self.lake.owned)

    def test_forgets_loaded_tables(self) -> None:
        created = self.lake.create_table(self.contract)
        self.tables.get(INVENTORY)
        self.lake.catalog.update_schema(created, INVENTORY_WITH_QUANTITY)

        self.tables.clear()

        assert self.tables.get(INVENTORY) == self.lake.table(self.contract)
        assert self.tables.get(INVENTORY) != created

    def test_forgets_tables_cached_as_missing(self) -> None:
        assert self.tables.get(INVENTORY) is None
        created = self.lake.create_table(self.contract)

        self.tables.clear()

        assert self.tables.get(INVENTORY) == created

    def test_clearing_an_empty_cache_leaves_it_usable(self) -> None:
        self.tables.clear()
        created = self.lake.create_table(self.contract)

        assert self.tables.get(INVENTORY) == created
