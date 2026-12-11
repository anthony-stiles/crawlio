import pytest
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.catalog import CatalogTable, NewTable
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeStatus, InlineSnapshot
from crawlio.ports.catalog import Catalog, CatalogConflict, NotOwned

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    Lake,
    table_contract,
)
from .schema_committer_fixtures import (
    FOREIGN_DEPLOYMENT,
    QUANTITY_ADDED,
    DelegatingCatalog,
    Scene,
)

LOST_OWNERS = [
    pytest.param(FOREIGN_DEPLOYMENT, id="foreign-owner"),
    pytest.param(None, id="missing-owner"),
]


def snapshot_of_table_owned_by(owner: str | None, schema: Schema) -> str:
    table = Lake.create().create_table(table_contract(), schema, owner=owner)

    return table.snapshot


class OwnershipLostCatalog(DelegatingCatalog):
    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        raise NotOwned(table.ref, FOREIGN_DEPLOYMENT, DEPLOYMENT)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        raise NotOwned(table.ref, FOREIGN_DEPLOYMENT, DEPLOYMENT)


class OwnershipTakenOnUpdateCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog, snapshot_of_the_taken_table: str) -> None:
        super().__init__(inner)
        self._snapshot = snapshot_of_the_taken_table
        self._is_takeover_pending = True

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if not self._is_takeover_pending:
            super().update_schema(table, schema, change_id=change_id)
            return
        self._is_takeover_pending = False
        self.update_attempts += 1
        self.restore(table, self._snapshot)
        raise CatalogConflict(table.ref)


class OwnerChangedBeforeUpdateCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog, snapshot_of_the_changed_table: str) -> None:
        super().__init__(inner)
        self._snapshot = snapshot_of_the_changed_table
        self._owned = OwnedCatalog(inner, DEPLOYMENT)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self.update_attempts += 1
        self.restore(table, self._snapshot)
        current = self.get_table(table.ref)
        if current is not None:
            self._owned.update_schema(current, schema, change_id="seed-owner-changed")


class StaleFirstReadCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self._is_first_read = True

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if not self._is_first_read:
            return super().get_table(ref)
        self._is_first_read = False

        return None


class TestOwnershipLostMidFlight:
    def test_reports_not_owned_when_the_catalog_refuses_the_update(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        scene.use_catalog(OwnershipLostCatalog(scene.lake.catalog))

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.NOT_OWNED
        assert result.events == ()
        assert scene.table() == before

    def test_reports_not_owned_when_the_catalog_refuses_the_creation(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        scene.use_catalog(OwnershipLostCatalog(scene.lake.catalog))

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.NOT_OWNED
        assert result.events == ()
        assert scene.table() is None
        assert scene.changes() == [scene.bootstrap_record(INVENTORY_SCHEMA)]


class TestOwnershipTakenDuringARetry:
    @pytest.mark.parametrize("new_owner", LOST_OWNERS)
    def test_reports_not_owned_once_the_refreshed_table_belongs_to_someone_else(
        self, new_owner: str | None
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        taken = snapshot_of_table_owned_by(new_owner, INVENTORY_SCHEMA)
        catalog = OwnershipTakenOnUpdateCatalog(scene.lake.catalog, taken)
        scene.use_catalog(catalog)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.NOT_OWNED
        assert result.events == ()
        assert result.table == scene.table()
        assert catalog.update_attempts == 1
        assert scene.changes() == [
            scene.record(
                scene.change_id(INVENTORY_WITH_QUANTITY, before),
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(before.snapshot),
                base_version_id=before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]
        assert scene.state.writes == ["add_change"]

    @pytest.mark.parametrize("new_owner", LOST_OWNERS)
    def test_does_not_resume_the_interrupted_change_on_a_table_it_no_longer_owns(
        self, new_owner: str | None
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        taken = snapshot_of_table_owned_by(new_owner, INVENTORY_WITH_QUANTITY)
        scene.use_catalog(OwnershipTakenOnUpdateCatalog(scene.lake.catalog, taken))

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.NOT_OWNED
        assert result.events == ()
        assert [change.status for change in scene.changes()] == [ChangeStatus.APPLYING]
        assert (
            scene.lake.state.remembered_schema(
                scene.ref, INVENTORY_WITH_QUANTITY.fingerprint()
            )
            is None
        )
        assert scene.table() != before

    def test_reports_not_owned_instead_of_unchanged_for_a_table_created_by_someone_else(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        foreign = scene.lake.create_table(
            scene.contract, INVENTORY_SCHEMA, owner=FOREIGN_DEPLOYMENT
        )
        catalog = StaleFirstReadCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.NOT_OWNED, foreign)
        assert catalog.create_attempts == 1
        assert scene.state.writes == ["add_change"]
        assert scene.changes() == [scene.bootstrap_record(INVENTORY_SCHEMA)]


class TestOwnershipRefusedByTheOwnedCatalog:
    @pytest.mark.parametrize("new_owner", LOST_OWNERS)
    def test_reports_not_owned_when_the_owner_changed_after_the_table_was_cached(
        self, new_owner: str | None
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        changed = snapshot_of_table_owned_by(new_owner, INVENTORY_SCHEMA)
        catalog = OwnerChangedBeforeUpdateCatalog(scene.lake.catalog, changed)
        scene.use_catalog(catalog)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        table = scene.table()
        assert result.decision is CommitDecision.NOT_OWNED
        assert result.events == ()
        assert catalog.update_attempts == 1
        assert table is not None
        assert table.schema == INVENTORY_SCHEMA
        assert table.owner == new_owner

    def test_leaves_the_change_applying_and_remembers_nothing(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        changed = snapshot_of_table_owned_by(None, INVENTORY_SCHEMA)
        scene.use_catalog(OwnerChangedBeforeUpdateCatalog(scene.lake.catalog, changed))

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert [change.status for change in scene.changes()] == [ChangeStatus.APPLYING]
        assert (
            scene.lake.state.remembered_schema(
                scene.ref, INVENTORY_WITH_QUANTITY.fingerprint()
            )
            is None
        )
