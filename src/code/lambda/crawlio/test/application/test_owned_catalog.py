from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    OWNER_PARAMETER,
    CatalogError,
    CatalogPartition,
    CatalogTable,
)
from crawlio.ports.catalog import CatalogConflict, NotOwned, PartitionBatchFailed

from ..contracts.catalog_contract import (
    BLANK_CHANGE_IDS,
    DEPLOYMENT,
    FIRST_CHANGE_ID,
    INVENTORY,
    NOVEMBER,
    OCTOBER,
    RATES,
    SCHEMA,
    SCHEMA_WITH_QUANTITY,
    SECOND_CHANGE_ID,
    SEEDED_CHANGE_ID,
    TABLE_PARAMETERS,
    existing_table,
    listed_partitions,
    new_table,
    parameters_stamped_with,
    partition,
)

FOREIGN_DEPLOYMENT = "other-prod"
FOREIGN_PARAMETERS = {**TABLE_PARAMETERS, OWNER_PARAMETER: FOREIGN_DEPLOYMENT}
UNOWNED_PARAMETERS = {"classification": "parquet"}
SIMILAR_OWNER_PARAMETERS = {**TABLE_PARAMETERS, OWNER_PARAMETER: f"{DEPLOYMENT}-eu"}
NOT_OWNED_PARAMETERS = [
    pytest.param(FOREIGN_PARAMETERS, id="foreign-owner"),
    pytest.param(UNOWNED_PARAMETERS, id="missing-owner"),
    pytest.param(SIMILAR_OWNER_PARAMETERS, id="owner-extending-the-deployment-name"),
]

TableMutation = Callable[[OwnedCatalog, CatalogTable], None]
StampedTableWrite = Callable[[OwnedCatalog, CatalogTable, str], None]


@dataclass(frozen=True, slots=True)
class StoredState:
    table: CatalogTable
    partitions: frozenset[CatalogPartition]


def update_schema(catalog: OwnedCatalog, table: CatalogTable) -> None:
    catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)


def restore_own_snapshot(catalog: OwnedCatalog, table: CatalogTable) -> None:
    catalog.restore(table, table.snapshot, change_id=FIRST_CHANGE_ID)


def create_partitions(catalog: OwnedCatalog, table: CatalogTable) -> None:
    catalog.create_partitions(table, [partition(NOVEMBER)])


def delete_partitions(catalog: OwnedCatalog, table: CatalogTable) -> None:
    catalog.delete_partitions(table, [OCTOBER])


def update_schema_stamped(
    catalog: OwnedCatalog, table: CatalogTable, change_id: str
) -> None:
    catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=change_id)


def restore_own_snapshot_stamped(
    catalog: OwnedCatalog, table: CatalogTable, change_id: str
) -> None:
    catalog.restore(table, table.snapshot, change_id=change_id)


def snapshot_of_a_table_with(parameters: Mapping[str, str]) -> str:
    catalog = InMemoryCatalog()
    catalog.create_table(replace(new_table(), parameters=parameters))
    table = catalog.get_table(INVENTORY)
    assert table is not None

    return table.snapshot


def snapshot_of_a_table_owned_by_the_deployment() -> str:
    return snapshot_of_a_table_with(TABLE_PARAMETERS)


TABLE_MUTATIONS = [
    pytest.param(update_schema, id="update-schema"),
    pytest.param(restore_own_snapshot, id="restore"),
    pytest.param(create_partitions, id="create-partitions"),
    pytest.param(delete_partitions, id="delete-partitions"),
]
STAMPED_REVISIONS = [
    pytest.param(update_schema_stamped, id="update-schema"),
    pytest.param(restore_own_snapshot_stamped, id="restore"),
]


class TestOwnedCatalogGuards:
    def setup_method(self) -> None:
        self.wrapped = InMemoryCatalog()
        self.owned = OwnedCatalog(self.wrapped, DEPLOYMENT)

    def seed_wrapped_table(self, parameters: Mapping[str, str]) -> CatalogTable:
        self.wrapped.create_table(replace(new_table(), parameters=parameters))
        table = self.wrapped.get_table(INVENTORY)
        assert table is not None
        self.wrapped.create_partitions(table, [partition(OCTOBER)])

        return table

    def wrapped_state(self) -> StoredState:
        table = self.wrapped.get_table(INVENTORY)
        assert table is not None

        return StoredState(table, frozenset(self.wrapped.list_partitions(table)))

    @pytest.mark.parametrize("mutation", TABLE_MUTATIONS)
    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_refuses_to_mutate_a_table_of_another_owner(
        self, mutation: TableMutation, parameters: Mapping[str, str]
    ) -> None:
        table = self.seed_wrapped_table(parameters)

        with pytest.raises(NotOwned) as refusal:
            mutation(self.owned, table)

        assert refusal.value.ref == INVENTORY
        assert refusal.value.owner == parameters.get(OWNER_PARAMETER)
        assert refusal.value.deployment == DEPLOYMENT

    @pytest.mark.parametrize("mutation", TABLE_MUTATIONS)
    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_leaves_the_wrapped_catalog_untouched_when_refusing(
        self, mutation: TableMutation, parameters: Mapping[str, str]
    ) -> None:
        table = self.seed_wrapped_table(parameters)
        before = self.wrapped_state()

        with pytest.raises(NotOwned):
            mutation(self.owned, table)

        assert self.wrapped_state() == before

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_refuses_to_restore_an_owned_snapshot_onto_a_table_of_another_owner(
        self, parameters: Mapping[str, str]
    ) -> None:
        current = self.seed_wrapped_table(parameters)

        with pytest.raises(NotOwned) as refusal:
            self.owned.restore(
                current,
                snapshot_of_a_table_owned_by_the_deployment(),
                change_id=FIRST_CHANGE_ID,
            )

        assert refusal.value.ref == INVENTORY
        assert refusal.value.owner == parameters.get(OWNER_PARAMETER)
        assert refusal.value.deployment == DEPLOYMENT

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_leaves_the_wrapped_catalog_untouched_when_refusing_an_owned_snapshot(
        self, parameters: Mapping[str, str]
    ) -> None:
        current = self.seed_wrapped_table(parameters)
        before = self.wrapped_state()

        with pytest.raises(NotOwned):
            self.owned.restore(
                current,
                snapshot_of_a_table_owned_by_the_deployment(),
                change_id=FIRST_CHANGE_ID,
            )

        assert self.wrapped_state() == before

    @pytest.mark.parametrize("snapshot_parameters", NOT_OWNED_PARAMETERS)
    def test_judges_a_restore_by_the_current_table_whoever_owned_the_snapshot(
        self, snapshot_parameters: Mapping[str, str]
    ) -> None:
        current = self.seed_wrapped_table(TABLE_PARAMETERS)
        before = self.wrapped_state()

        self.owned.restore(
            current,
            snapshot_of_a_table_with(snapshot_parameters),
            change_id=FIRST_CHANGE_ID,
        )

        assert self.wrapped_state() != before

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_refuses_a_table_of_another_owner_before_reading_the_snapshot(
        self, parameters: Mapping[str, str]
    ) -> None:
        current = self.seed_wrapped_table(parameters)
        before = self.wrapped_state()

        with pytest.raises(NotOwned):
            self.owned.restore(current, "not json", change_id=FIRST_CHANGE_ID)

        assert self.wrapped_state() == before

    @pytest.mark.parametrize("mutation", TABLE_MUTATIONS)
    def test_applies_mutations_of_owned_tables_to_the_wrapped_catalog(
        self, mutation: TableMutation
    ) -> None:
        table = self.seed_wrapped_table(TABLE_PARAMETERS)
        before = self.wrapped_state()

        mutation(self.owned, table)

        assert self.wrapped_state() != before

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_refuses_to_create_a_table_it_would_not_own(
        self, parameters: Mapping[str, str]
    ) -> None:
        requested = replace(new_table(), parameters=parameters)

        with pytest.raises(NotOwned) as refusal:
            self.owned.create_table(requested, change_id=FIRST_CHANGE_ID)

        assert refusal.value.ref == INVENTORY
        assert refusal.value.owner == requested.owner
        assert refusal.value.deployment == DEPLOYMENT

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_leaves_nothing_behind_when_refusing_to_create_a_table(
        self, parameters: Mapping[str, str]
    ) -> None:
        with pytest.raises(NotOwned):
            self.owned.create_table(
                replace(new_table(), parameters=parameters),
                change_id=FIRST_CHANGE_ID,
            )

        assert self.wrapped.get_table(INVENTORY) is None

    def test_creates_tables_in_the_wrapped_catalog_for_its_deployment(self) -> None:
        self.owned.create_table(new_table(), change_id=FIRST_CHANGE_ID)

        assert self.wrapped.get_table(INVENTORY) is not None

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_refuses_a_table_it_would_not_own_before_noticing_it_exists(
        self, parameters: Mapping[str, str]
    ) -> None:
        self.seed_wrapped_table(parameters)

        with pytest.raises(NotOwned):
            self.owned.create_table(
                replace(new_table(), parameters=parameters),
                change_id=FIRST_CHANGE_ID,
            )

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_never_takes_over_an_existing_table_of_another_owner(
        self, parameters: Mapping[str, str]
    ) -> None:
        self.seed_wrapped_table(parameters)
        before = self.wrapped_state()

        with pytest.raises(CatalogConflict):
            self.owned.create_table(
                new_table(schema=SCHEMA_WITH_QUANTITY), change_id=FIRST_CHANGE_ID
            )

        assert self.wrapped_state() == before

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_reads_tables_of_another_owner_unchanged(
        self, parameters: Mapping[str, str]
    ) -> None:
        table = self.seed_wrapped_table(parameters)

        assert self.owned.get_table(INVENTORY) == table

    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_reads_partitions_of_another_owner_unchanged(
        self, parameters: Mapping[str, str]
    ) -> None:
        table = self.seed_wrapped_table(parameters)

        found = self.owned.get_partitions(table, [OCTOBER, NOVEMBER])

        assert dict(found) == {OCTOBER: partition(OCTOBER)}
        assert list(self.owned.list_partitions(table)) == [partition(OCTOBER)]


class TestOwnedCatalogPassThrough:
    def setup_method(self) -> None:
        self.wrapped = InMemoryCatalog()
        self.owned = OwnedCatalog(self.wrapped, DEPLOYMENT)
        self.wrapped.create_table(new_table())
        self.table = existing_table(self.wrapped)

    def test_reads_an_unknown_table_as_missing(self) -> None:
        assert self.owned.get_table(RATES) is None

    def test_reads_an_owned_table_unchanged(self) -> None:
        assert self.owned.get_table(INVENTORY) == self.table

    def test_creates_the_partitions_it_is_given_in_the_wrapped_catalog(self) -> None:
        self.owned.create_partitions(
            self.table, [partition(OCTOBER), partition(NOVEMBER)]
        )

        assert listed_partitions(self.wrapped, self.table) == {
            partition(OCTOBER),
            partition(NOVEMBER),
        }

    def test_reads_back_the_partitions_it_created(self) -> None:
        self.owned.create_partitions(self.table, [partition(OCTOBER)])

        found = self.owned.get_partitions(self.table, [OCTOBER, NOVEMBER])

        assert dict(found) == {OCTOBER: partition(OCTOBER)}
        assert list(self.owned.list_partitions(self.table)) == [partition(OCTOBER)]

    def test_deletes_the_partitions_it_is_given_from_the_wrapped_catalog(self) -> None:
        self.wrapped.create_partitions(
            self.table, [partition(OCTOBER), partition(NOVEMBER)]
        )

        self.owned.delete_partitions(self.table, [OCTOBER])

        assert listed_partitions(self.wrapped, self.table) == {partition(NOVEMBER)}

    def test_reports_the_partition_failures_of_the_wrapped_catalog(self) -> None:
        self.wrapped.fail_next_partition_write(OCTOBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            self.owned.create_partitions(
                self.table, [partition(OCTOBER), partition(NOVEMBER)]
            )

        assert [failure.values for failure in failed.value.failures] == [OCTOBER]
        assert listed_partitions(self.wrapped, self.table) == {partition(NOVEMBER)}


class TestOwnedCatalogStamps:
    def setup_method(self) -> None:
        self.wrapped = InMemoryCatalog()
        self.owned = OwnedCatalog(self.wrapped, DEPLOYMENT)

    def stored_table(self) -> CatalogTable:
        table = self.wrapped.get_table(INVENTORY)
        assert table is not None

        return table

    def seed_owned_table(self) -> CatalogTable:
        self.wrapped.create_table(new_table())

        return self.stored_table()

    def test_passes_the_change_id_of_a_creation_to_the_wrapped_catalog(self) -> None:
        self.owned.create_table(new_table(), change_id=FIRST_CHANGE_ID)

        stored = self.stored_table()
        assert stored.change_id == FIRST_CHANGE_ID
        assert dict(stored.parameters) == parameters_stamped_with(FIRST_CHANGE_ID)

    def test_passes_the_change_id_of_a_schema_update_to_the_wrapped_catalog(
        self,
    ) -> None:
        table = self.seed_owned_table()

        self.owned.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)

        stored = self.stored_table()
        assert stored.schema == SCHEMA_WITH_QUANTITY
        assert stored.change_id == FIRST_CHANGE_ID
        assert dict(stored.parameters) == parameters_stamped_with(FIRST_CHANGE_ID)

    def test_passes_the_change_id_of_a_restore_to_the_wrapped_catalog(self) -> None:
        earlier = self.seed_owned_table()
        self.wrapped.update_schema(
            earlier, SCHEMA_WITH_QUANTITY, change_id=SECOND_CHANGE_ID
        )

        self.owned.restore(
            self.stored_table(), earlier.snapshot, change_id=FIRST_CHANGE_ID
        )

        stored = self.stored_table()
        assert stored.schema == SCHEMA
        assert stored.change_id == FIRST_CHANGE_ID
        assert dict(stored.parameters) == parameters_stamped_with(FIRST_CHANGE_ID)

    def test_keeps_owning_the_tables_it_stamped(self) -> None:
        self.owned.create_table(new_table(), change_id=FIRST_CHANGE_ID)

        self.owned.update_schema(
            self.stored_table(), SCHEMA_WITH_QUANTITY, change_id=SECOND_CHANGE_ID
        )

        assert self.stored_table().change_id == SECOND_CHANGE_ID

    @pytest.mark.parametrize("revise", STAMPED_REVISIONS)
    @pytest.mark.parametrize("parameters", NOT_OWNED_PARAMETERS)
    def test_leaves_the_stamp_of_a_table_of_another_owner_untouched_when_refusing(
        self, revise: StampedTableWrite, parameters: Mapping[str, str]
    ) -> None:
        self.wrapped.create_table(
            replace(
                new_table(),
                parameters={**parameters, CHANGE_ID_PARAMETER: SEEDED_CHANGE_ID},
            )
        )
        table = self.stored_table()

        with pytest.raises(NotOwned):
            revise(self.owned, table, FIRST_CHANGE_ID)

        stored = self.stored_table()
        assert stored == table
        assert stored.change_id == SEEDED_CHANGE_ID

    @pytest.mark.parametrize("blank", BLANK_CHANGE_IDS)
    def test_creates_nothing_for_a_blank_change_id(self, blank: str) -> None:
        with pytest.raises(CatalogError):
            self.owned.create_table(new_table(), change_id=blank)

        assert self.wrapped.get_table(INVENTORY) is None

    @pytest.mark.parametrize("blank", BLANK_CHANGE_IDS)
    @pytest.mark.parametrize("revise", STAMPED_REVISIONS)
    def test_changes_nothing_for_a_blank_change_id(
        self, revise: StampedTableWrite, blank: str
    ) -> None:
        table = self.seed_owned_table()

        with pytest.raises(CatalogError):
            revise(self.owned, table, blank)

        assert self.stored_table() == table


class TestNotOwned:
    def test_exposes_the_table_its_owner_and_the_deployment(self) -> None:
        refusal = NotOwned(INVENTORY, FOREIGN_DEPLOYMENT, DEPLOYMENT)

        assert refusal.ref == INVENTORY
        assert refusal.owner == FOREIGN_DEPLOYMENT
        assert refusal.deployment == DEPLOYMENT

    def test_names_the_table_its_owner_and_the_deployment_in_the_message(self) -> None:
        message = str(NotOwned(INVENTORY, FOREIGN_DEPLOYMENT, DEPLOYMENT))

        assert INVENTORY.qualified_name in message
        assert FOREIGN_DEPLOYMENT in message
        assert DEPLOYMENT in message

    def test_accepts_a_table_without_an_owner(self) -> None:
        refusal = NotOwned(INVENTORY, None, DEPLOYMENT)

        assert refusal.owner is None
