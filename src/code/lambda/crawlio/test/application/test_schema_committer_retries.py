from random import Random

import pytest
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import SchemaQuarantined
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ArchivedSnapshot,
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
)
from crawlio.ports.catalog import Catalog, CatalogConflict

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    Lake,
    table_contract,
)
from .schema_committer_fixtures import (
    QUANTITY_ADDED,
    REGION_SCHEMA,
    REGION_WITH_QUANTITY,
    ConflictingCatalog,
    DelegatingCatalog,
    RivalWinsCatalog,
    Scene,
    change_id_for,
)

DEFAULT_MAX_ATTEMPTS = 3


class StateObservingCatalog(DelegatingCatalog):
    def __init__(self, lake: Lake, ref: TableRef) -> None:
        super().__init__(lake.catalog)
        self._lake = lake
        self._ref = ref
        self.changes_seen_at_update: list[tuple[ChangeRecord, ...]] = []
        self.archived_snapshots_seen_at_update: list[str] = []

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        seen = tuple(self._lake.state.changes(self._ref))
        self.changes_seen_at_update.append(seen)
        for change in seen:
            if isinstance(change.previous_snapshot, ArchivedSnapshot):
                archived = self._lake.archive.get(change.previous_snapshot.uri)
                self.archived_snapshots_seen_at_update.append(archived.decode())
        super().update_schema(table, schema, change_id=change_id)


class DroppedOnUpdateCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self._is_dropped = False

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if self._is_dropped:
            return None

        return super().get_table(ref)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self.update_attempts += 1
        self._is_dropped = True
        raise CatalogConflict(table.ref)


class TestWriteAheadOfCatalogUpdate:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.catalog = StateObservingCatalog(self.scene.lake, self.scene.ref)
        self.scene.use_catalog(self.catalog)
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)

    def test_records_applying_with_the_previous_snapshot_before_updating_the_catalog(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.catalog.changes_seen_at_update == [
            (
                self.scene.record(
                    self.change_id,
                    ChangeStatus.APPLYING,
                    (QUANTITY_ADDED,),
                    INVENTORY_WITH_QUANTITY,
                    InlineSnapshot.of(self.before.snapshot),
                    base_version_id=self.before.version_id,
                    target=INVENTORY_WITH_QUANTITY,
                ),
            )
        ]

    def test_leaves_the_same_change_applying_after_the_catalog_update(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.catalog.update_attempts == 1
        assert self.scene.changes() == [
            self.scene.record(
                self.change_id,
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]

    def test_archives_a_large_snapshot_before_updating_the_catalog(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        large = scene.create_table(
            parameters={"notes": Random(7).randbytes(500_000).hex()}
        )
        catalog = StateObservingCatalog(scene.lake, scene.ref)
        scene.use_catalog(catalog)

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert catalog.archived_snapshots_seen_at_update == [large.snapshot]


class TestCompareAndSwapRetries:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)

    def test_succeeds_on_the_second_attempt_after_one_conflict(self) -> None:
        self.scene.lake.catalog.fail_next_update_with_conflict()

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == self.scene.table()
        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_QUANTITY
        assert result.table.version_id == "2"

    def test_publishes_one_schema_changed_after_one_conflict(self) -> None:
        self.scene.lake.catalog.fail_next_update_with_conflict()

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.events == (
            self.scene.schema_changed(
                self.change_id,
                (QUANTITY_ADDED,),
                INVENTORY_SCHEMA,
                INVENTORY_WITH_QUANTITY,
            ),
        )

    def test_leaves_exactly_one_applying_record_after_one_conflict(self) -> None:
        self.scene.lake.catalog.fail_next_update_with_conflict()

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [
            self.scene.record(
                self.change_id,
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]

    def test_redecides_against_the_version_a_rival_wrote_with_a_new_change_id(
        self,
    ) -> None:
        self.scene.use_catalog(RivalWinsCatalog(self.scene.lake.catalog, REGION_SCHEMA))
        rival_change_id = change_id_for(self.scene.ref, INVENTORY_WITH_QUANTITY, "2")

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == self.scene.table()
        assert result.table is not None
        assert result.table.schema == REGION_WITH_QUANTITY
        assert result.events == (
            self.scene.schema_changed(
                rival_change_id,
                (QUANTITY_ADDED,),
                REGION_SCHEMA,
                REGION_WITH_QUANTITY,
            ),
        )

    def test_supersedes_the_abandoned_attempt(self) -> None:
        self.scene.use_catalog(RivalWinsCatalog(self.scene.lake.catalog, REGION_SCHEMA))
        rival_change_id = change_id_for(self.scene.ref, INVENTORY_WITH_QUANTITY, "2")

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        records = {record.id: record for record in self.scene.changes()}
        assert records[self.change_id] == self.scene.record(
            self.change_id,
            ChangeStatus.SUPERSEDED,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
            InlineSnapshot.of(self.before.snapshot),
            base_version_id=self.before.version_id,
            target=INVENTORY_WITH_QUANTITY,
        )
        assert records[rival_change_id].status is ChangeStatus.APPLYING
        assert len(records) == 2

    def test_resumes_when_a_rival_applied_the_same_change(self) -> None:
        self.scene.use_catalog(RivalWinsCatalog(self.scene.lake.catalog))

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    self.change_id,
                    (QUANTITY_ADDED,),
                    INVENTORY_SCHEMA,
                    INVENTORY_WITH_QUANTITY,
                ),
            ),
        )
        assert self.scene.changes() == [
            self.scene.record(
                self.change_id,
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]

    def test_resumes_the_bootstrap_when_a_rival_created_the_same_table_first(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        catalog = RivalWinsCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            scene.table(),
            (scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert catalog.create_attempts == 1
        assert scene.changes() == [scene.bootstrap_record(INVENTORY_SCHEMA)]


class TestExhaustedAttempts:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.catalog = ConflictingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)

    def test_gives_up_after_three_update_attempts_by_default(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.CONFLICTED, self.before)
        assert self.catalog.update_attempts == DEFAULT_MAX_ATTEMPTS

    @pytest.mark.parametrize("max_attempts", [1, 2, 5])
    def test_gives_up_after_exactly_the_allowed_number_of_attempts(
        self, max_attempts: int
    ) -> None:
        self.scene.allow_attempts(max_attempts)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.CONFLICTED
        assert result.events == ()
        assert self.catalog.update_attempts == max_attempts

    def test_keeps_the_catalog_table_and_the_single_applying_record(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.table == self.scene.table() == self.before
        assert self.scene.changes() == [
            self.scene.record(
                self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before),
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]

    def test_tries_again_on_the_next_commit_instead_of_remembering_the_conflict(
        self,
    ) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.catalog.is_conflicting = False

        second = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert first.decision is CommitDecision.CONFLICTED
        assert second.decision is CommitDecision.EVOLVED
        assert self.catalog.update_attempts == DEFAULT_MAX_ATTEMPTS + 1
        assert len(self.scene.changes()) == 1
        assert self.scene.changes()[0].status is ChangeStatus.APPLYING

    def test_counts_a_conflicting_table_creation_as_an_attempt(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        catalog = ConflictingCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.CONFLICTED, None)
        assert catalog.create_attempts == DEFAULT_MAX_ATTEMPTS
        assert scene.table() is None
        assert scene.changes() == [scene.bootstrap_record(INVENTORY_SCHEMA)]


class TestConflictOutcomes:
    def test_reports_the_table_a_rival_wrote_when_the_attempts_run_out(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        scene.use_catalog(RivalWinsCatalog(scene.lake.catalog, REGION_SCHEMA))
        scene.allow_attempts(1)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.CONFLICTED, scene.table())
        assert result.table is not None
        assert result.table.version_id != before.version_id
        assert result.table.schema == REGION_SCHEMA

    def test_announces_a_missing_table_when_it_vanishes_between_attempts(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        catalog = DroppedOnUpdateCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        announcement = SchemaQuarantined.table_missing(scene.ref, scene.sample, NOW)
        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (announcement,)
        )
        assert catalog.update_attempts == 1
        assert [change.status for change in scene.changes()] == [ChangeStatus.APPLYING]
        assert scene.table() == before
