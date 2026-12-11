from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    change_id,
)
from crawlio.domain.catalog import CatalogTable, NewTable
from crawlio.domain.events import SchemaChangeCause, SchemaChanged
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    Lake,
    table_contract,
)
from .schema_committer_fixtures import (
    ConflictingCatalog,
    DelegatingCatalog,
    RivalWinsCatalog,
    Scene,
    change_id_for,
    change_ids_of,
    schema_changed_event_ids_of,
)

LATER = timedelta(minutes=5)
EARLIER = timedelta(hours=1)
ID_ONLY_SCHEMA = Schema((Column.of("id", "bigint"),))
QUANTITY_WITHOUT_NAME = Schema(
    (Column.of("id", "bigint"), Column.of("quantity", "int"))
)
NAME_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "name", None, PrimitiveType("string")
)
WITH_QUANTITY_COLUMNS_ADDED = (
    SchemaChange(ChangeKind.COLUMN_ADDED, "id", None, PrimitiveType("bigint")),
    SchemaChange(ChangeKind.COLUMN_ADDED, "name", None, PrimitiveType("string")),
    SchemaChange(ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")),
)
WITH_QUANTITY_COLUMNS_APPLIED = tuple(
    ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
    for change in WITH_QUANTITY_COLUMNS_ADDED
)


class CreationObservingCatalog(DelegatingCatalog):
    def __init__(self, lake: Lake, ref: TableRef) -> None:
        super().__init__(lake.catalog)
        self._lake = lake
        self._ref = ref
        self.changes_seen_at_creation: list[tuple[ChangeRecord, ...]] = []

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        self.changes_seen_at_creation.append(tuple(self._lake.state.changes(self._ref)))
        super().create_table(table, change_id=change_id)


def replayed_creation(scene: Scene, current: Schema) -> SchemaChanged:
    return SchemaChanged.bootstrap(
        scene.ref,
        scene.bootstrap_id(INVENTORY_SCHEMA),
        INVENTORY_SCHEMA,
        current.fingerprint(),
        NOW,
    )


class TestBootstrapEvent:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        self.fingerprint = INVENTORY_WITH_QUANTITY.fingerprint()
        self.bootstrap_id = change_id(self.scene.ref, self.fingerprint, None)

    def test_announces_the_creation_as_a_bootstrap_schema_change(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.events == (
            SchemaChanged(
                self.scene.ref,
                self.bootstrap_id,
                WITH_QUANTITY_COLUMNS_ADDED,
                None,
                self.fingerprint,
                NOW,
                SchemaChangeCause.BOOTSTRAP,
            ),
        )
        assert result.events == (
            SchemaChanged.bootstrap(
                self.scene.ref,
                self.bootstrap_id,
                INVENTORY_WITH_QUANTITY,
                self.fingerprint,
                NOW,
            ),
        )

    def test_dates_the_event_with_the_clock_at_creation(self) -> None:
        self.scene.lake.clock.advance(LATER)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.events == (
            SchemaChanged.bootstrap(
                self.scene.ref,
                self.bootstrap_id,
                INVENTORY_WITH_QUANTITY,
                self.fingerprint,
                NOW + LATER,
            ),
        )


class TestBootstrapWriteAhead:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        self.fingerprint = INVENTORY_WITH_QUANTITY.fingerprint()
        self.bootstrap_id = change_id(self.scene.ref, self.fingerprint, None)

    def applying_record(self, created_at_offset: timedelta) -> ChangeRecord:
        return ChangeRecord(
            self.bootstrap_id,
            self.scene.ref,
            ChangeStatus.APPLYING,
            WITH_QUANTITY_COLUMNS_APPLIED,
            self.fingerprint,
            self.scene.sample,
            None,
            NOW + created_at_offset,
            None,
            self.fingerprint,
        )

    def test_records_one_added_column_per_created_column_as_applying(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [self.applying_record(timedelta())]

    def test_dates_the_record_with_the_clock_at_creation(self) -> None:
        self.scene.lake.clock.advance(LATER)

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [self.applying_record(LATER)]

    def test_records_the_change_before_the_table_is_created(self) -> None:
        catalog = CreationObservingCatalog(self.scene.lake, self.scene.ref)
        self.scene.use_catalog(catalog)

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert catalog.changes_seen_at_creation == [
            (self.applying_record(timedelta()),)
        ]

    def test_writes_the_record_before_remembering_the_schema(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.state.writes == ["add_change", "remember_schema"]

    def test_marks_the_record_applied_once_the_event_is_delivered(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        self.scene.confirm(result)

        assert self.scene.changes() == [
            self.applying_record(timedelta()).with_status(ChangeStatus.APPLIED)
        ]

    def test_keeps_the_record_applying_when_another_event_is_delivered(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        self.scene.committer.confirm_delivered(self.scene.ref, ["another-event"])

        assert self.scene.changes() == [self.applying_record(timedelta())]


class TestBootstrapResume:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

    def test_publishes_the_same_event_id_in_the_next_invocation_until_confirmed(
        self,
    ) -> None:
        first = self.scene.commit(INVENTORY_SCHEMA)
        self.scene.start_new_invocation()
        second = self.scene.commit(INVENTORY_SCHEMA)
        self.scene.start_new_invocation()

        third = self.scene.commit(INVENTORY_SCHEMA)

        assert second == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert third == second
        assert schema_changed_event_ids_of(second) == schema_changed_event_ids_of(first)
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_dates_the_resumed_event_with_the_clock_of_the_resume(self) -> None:
        first = self.scene.commit(INVENTORY_SCHEMA)
        self.scene.lake.clock.advance(LATER)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_SCHEMA)

        assert again.events == (
            SchemaChanged.bootstrap(
                self.scene.ref,
                self.scene.bootstrap_id(INVENTORY_SCHEMA),
                INVENTORY_SCHEMA,
                INVENTORY_SCHEMA.fingerprint(),
                NOW + LATER,
            ),
        )
        assert schema_changed_event_ids_of(again) == schema_changed_event_ids_of(first)
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_resumes_a_creation_that_crashed_after_the_table_was_created(self) -> None:
        self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.lake.state.record_change(
            self.scene.bootstrap_record(INVENTORY_SCHEMA)
        )

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]
        assert self.scene.state.writes == ["remember_schema"]

    def test_creates_the_table_after_a_crash_before_the_creation(self) -> None:
        self.scene.lake.state.record_change(
            self.scene.bootstrap_record(INVENTORY_SCHEMA)
        )

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_resumes_a_creation_even_once_the_table_holds_another_schema(
        self,
    ) -> None:
        self.scene.create_table(INVENTORY_WITH_QUANTITY)
        stale = self.scene.bootstrap_record(INVENTORY_SCHEMA)
        self.scene.lake.state.record_change(stale)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (replayed_creation(self.scene, INVENTORY_WITH_QUANTITY),),
        )
        assert self.scene.changes() == [stale]
        assert self.scene.state.writes == ["remember_schema"]

    def test_does_not_let_a_stale_creation_hide_an_interrupted_evolution(self) -> None:
        table = self.scene.create_table(INVENTORY_WITH_QUANTITY)
        stale = replace(
            self.scene.bootstrap_record(INVENTORY_SCHEMA), created_at=NOW - EARLIER
        )
        interrupted = self.scene.record(
            "interrupted-change",
            ChangeStatus.APPLYING,
            (NAME_ADDED,),
            INVENTORY_SCHEMA,
            InlineSnapshot.of(table.snapshot),
        )
        self.scene.lake.state.record_change(stale)
        self.scene.lake.state.record_change(interrupted)

        result = self.scene.commit(INVENTORY_SCHEMA)

        quantity_without_name = Schema(
            (Column.of("id", "bigint"), Column.of("quantity", "int"))
        )
        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    "interrupted-change",
                    (NAME_ADDED,),
                    quantity_without_name,
                    INVENTORY_WITH_QUANTITY,
                ),
            ),
        )
        assert self.scene.changes() == [stale, interrupted]


class TestBootstrapResumeConfirmation:
    def test_does_not_serve_a_resumed_creation_again_once_it_was_confirmed(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        scene.commit(INVENTORY_SCHEMA)
        scene.start_new_invocation()
        resumed = scene.commit(INVENTORY_SCHEMA)
        scene.confirm(resumed)

        again = scene.commit(INVENTORY_SCHEMA)

        assert resumed.decision is CommitDecision.CREATED
        assert again == SchemaCommit(CommitDecision.UNCHANGED, scene.table())
        assert scene.changes() == [
            scene.bootstrap_record(INVENTORY_SCHEMA, ChangeStatus.APPLIED)
        ]


class TestResumeOrdering:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

    def interrupted_evolution(
        self, identity: str, table: CatalogTable, created_at_offset: timedelta
    ) -> ChangeRecord:
        return replace(
            self.scene.record(
                identity,
                ChangeStatus.APPLYING,
                (NAME_ADDED,),
                INVENTORY_SCHEMA,
                InlineSnapshot.of(table.snapshot),
            ),
            created_at=NOW + created_at_offset,
        )

    def creation(self, created_at_offset: timedelta) -> ChangeRecord:
        return replace(
            self.scene.bootstrap_record(INVENTORY_SCHEMA),
            created_at=NOW + created_at_offset,
        )

    def record_all(self, *records: ChangeRecord) -> None:
        for record in records:
            self.scene.lake.state.record_change(record)

    def test_replays_a_newer_creation_before_an_older_interrupted_evolution(
        self,
    ) -> None:
        table = self.scene.create_table(INVENTORY_WITH_QUANTITY)
        interrupted = self.interrupted_evolution("interrupted-change", table, -EARLIER)
        stale = self.creation(LATER)
        self.record_all(stale, interrupted)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (replayed_creation(self.scene, INVENTORY_WITH_QUANTITY),),
        )
        assert self.scene.changes() == [interrupted, stale]

    def test_resumes_the_newest_of_several_interrupted_evolutions(self) -> None:
        table = self.scene.create_table(INVENTORY_WITH_QUANTITY)
        older = self.interrupted_evolution("older-change", table, -EARLIER)
        newer = self.interrupted_evolution("newer-change", table, timedelta())
        self.record_all(newer, older)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    "newer-change",
                    (NAME_ADDED,),
                    QUANTITY_WITHOUT_NAME,
                    INVENTORY_WITH_QUANTITY,
                ),
            ),
        )
        assert self.scene.changes() == [older, newer]

    def test_resumes_a_creation_newer_than_an_interrupted_evolution(self) -> None:
        table = self.scene.create_table(INVENTORY_SCHEMA)
        older = self.interrupted_evolution("interrupted-change", table, -EARLIER)
        newer = self.creation(timedelta())
        self.record_all(older, newer)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert self.scene.changes() == [older, newer]

    def test_resumes_an_interrupted_evolution_newer_than_a_creation(self) -> None:
        table = self.scene.create_table(INVENTORY_SCHEMA)
        older = self.creation(-EARLIER)
        newer = self.interrupted_evolution("interrupted-change", table, timedelta())
        self.record_all(older, newer)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    "interrupted-change",
                    (NAME_ADDED,),
                    ID_ONLY_SCHEMA,
                    INVENTORY_SCHEMA,
                ),
            ),
        )
        assert self.scene.changes() == [older, newer]


class TestBootstrapRivals:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

    def test_replays_the_creation_when_a_rival_created_a_table_with_more_columns(
        self,
    ) -> None:
        catalog = RivalWinsCatalog(self.scene.lake.catalog, INVENTORY_WITH_QUANTITY)
        self.scene.use_catalog(catalog)

        result = self.scene.commit(INVENTORY_SCHEMA)

        table = self.scene.table()
        assert result == SchemaCommit(
            CommitDecision.CREATED,
            table,
            (replayed_creation(self.scene, INVENTORY_WITH_QUANTITY),),
        )
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert catalog.create_attempts == 1
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_stops_replaying_the_creation_once_it_was_confirmed(self) -> None:
        catalog = RivalWinsCatalog(self.scene.lake.catalog, INVENTORY_WITH_QUANTITY)
        self.scene.use_catalog(catalog)
        first = self.scene.commit(INVENTORY_SCHEMA)
        self.scene.confirm(first)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_SCHEMA)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())
        assert self.scene.changes() == [
            self.scene.bootstrap_record(INVENTORY_SCHEMA, ChangeStatus.APPLIED)
        ]

    def test_evolves_the_rivals_table_without_a_bootstrap_event(self) -> None:
        catalog = RivalWinsCatalog(self.scene.lake.catalog, ID_ONLY_SCHEMA)
        self.scene.use_catalog(catalog)

        result = self.scene.commit(INVENTORY_SCHEMA)

        evolution_id = change_id_for(self.scene.ref, INVENTORY_SCHEMA, "1")
        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    evolution_id, (NAME_ADDED,), ID_ONLY_SCHEMA, INVENTORY_SCHEMA
                ),
            ),
        )
        assert {record.id: record.status for record in self.scene.changes()} == {
            self.scene.bootstrap_id(INVENTORY_SCHEMA): ChangeStatus.APPLYING,
            evolution_id: ChangeStatus.APPLYING,
        }


class TestBootstrapConflictingOnEveryAttempt:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        self.catalog = ConflictingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)

    def test_reports_the_conflict_without_a_table_or_events(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.CONFLICTED, None)
        assert self.scene.table() is None

    def test_keeps_the_single_applying_creation_record(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_creates_the_table_once_the_conflict_clears_under_the_same_record(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_SCHEMA)
        self.catalog.is_conflicting = False

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]


class TestBootstrapChangeIdentity:
    @pytest.mark.parametrize(
        "observed", [INVENTORY_SCHEMA, INVENTORY_WITH_QUANTITY], ids=["two", "three"]
    )
    def test_gives_the_creation_a_change_id_without_a_table_version(
        self, observed: Schema
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

        result = scene.commit(observed)

        assert change_ids_of(result) == [
            change_id(scene.ref, observed.fingerprint(), None)
        ]
        assert change_ids_of(result) == [change_id_for(scene.ref, observed, None)]
        assert [change.id for change in scene.changes()] == change_ids_of(result)
