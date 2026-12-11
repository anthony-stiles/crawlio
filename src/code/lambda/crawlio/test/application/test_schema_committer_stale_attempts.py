from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, CrashTiming, PortCall
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.events import SchemaChangeCause, SchemaChanged, SchemaQuarantined
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    Lake,
)
from .stale_applying_fixtures import (
    IGNORING_COLUMN_DIFFERENCES,
    INVENTORY_WITH_PRICE,
    NEVER_REOPENED_STATUSES,
    ReportedVersionCatalog,
    Scene,
    SwappableCatalog,
)

BEFORE_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE)
AFTER_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.AFTER)
AFTER_CREATION = CrashPoint(PortCall.CATALOG_CREATE_TABLE, CrashTiming.AFTER)
LATER = timedelta(minutes=5)
EARLIER = timedelta(hours=2)
IGNORED = IGNORING_COLUMN_DIFFERENCES
PROPOSE_ADDED_FIELDS = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.FIELD_ADDED: EvolutionAction.PROPOSE}
)
DETAILS_SCHEMA = Schema(
    (Column.of("id", "bigint"), Column.of("details", "struct<color:string>"))
)
DETAILS_WITH_QUANTITY = DETAILS_SCHEMA.with_columns((Column.of("quantity", "int"),))
DETAILS_WITH_SIZE_AND_QUANTITY = Schema(
    (
        Column.of("id", "bigint"),
        Column.of("details", "struct<color:string,size:int>"),
        Column.of("quantity", "int"),
    )
)
DETAILS_WITH_PRICE = DETAILS_SCHEMA.with_columns((Column.of("price", "double"),))
ADDED_PATHS = {"quantity", "details.size"}


def schema_changed_events(result: SchemaCommit) -> list[SchemaChanged]:
    return [event for event in result.events if isinstance(event, SchemaChanged)]


def interrupted_evolution(crash: CrashPoint = BEFORE_UPDATE) -> Scene:
    scene = Scene(ADDITIVE)
    scene.create_table(INVENTORY_SCHEMA)
    scene.crash_at(crash, INVENTORY_WITH_QUANTITY)

    return scene


class TestResumeReturnsOnlyWhatItJustRead:
    def test_returns_the_table_the_fresh_read_found_when_the_catalog_moved(
        self,
    ) -> None:
        scene = interrupted_evolution()
        scene.tables.get(scene.ref)
        fresh = scene.apply_elsewhere(INVENTORY_WITH_PRICE)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == fresh

    def test_describes_a_replayed_evolution_by_the_fingerprint_of_the_returned_table(
        self,
    ) -> None:
        scene = interrupted_evolution()
        scene.tables.get(scene.ref)
        scene.apply_elsewhere(INVENTORY_WITH_PRICE)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        (changed,) = schema_changed_events(result)
        assert result.table is not None
        assert changed.fingerprint == result.table.schema.fingerprint()
        assert changed.fingerprint == INVENTORY_WITH_PRICE.fingerprint()

    def test_returns_the_table_the_fresh_read_found_when_a_creation_is_replayed(
        self,
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        scene.crash_at(AFTER_CREATION, INVENTORY_SCHEMA)
        scene.tables.get(scene.ref)
        fresh = scene.apply_elsewhere(INVENTORY_WITH_PRICE)

        result = scene.commit(INVENTORY_SCHEMA, IGNORED)

        (changed,) = schema_changed_events(result)
        assert result.decision is CommitDecision.CREATED
        assert result.table == fresh
        assert changed.cause is SchemaChangeCause.BOOTSTRAP
        assert changed.fingerprint == fresh.schema.fingerprint()

    def test_returns_the_table_it_read_when_the_interrupted_update_had_landed(
        self,
    ) -> None:
        scene = interrupted_evolution(AFTER_UPDATE)
        scene.tables.get(scene.ref)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == scene.table()

    def test_returns_the_fresh_table_when_its_version_alone_changed(self) -> None:
        scene = Scene(ADDITIVE)
        catalog = ReportedVersionCatalog(scene.lake.catalog, "7")
        scene.use_catalog(catalog)
        scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(AFTER_UPDATE, INVENTORY_WITH_QUANTITY)
        scene.tables.get(scene.ref)
        catalog.report("8")

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table is not None
        assert result.table.version_id == "8"

    def test_keeps_the_superseded_marks_it_wrote_from_the_fresh_read(self) -> None:
        scene = Scene(ADDITIVE)
        catalog = ReportedVersionCatalog(scene.lake.catalog, "7")
        scene.use_catalog(catalog)
        before = scene.create_table(INVENTORY_SCHEMA)
        provably_stale = scene.record(
            "stale-change",
            INVENTORY_WITH_QUANTITY,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            base_version_id="8",
            target=INVENTORY_WITH_QUANTITY,
        )
        scene.state.seed(provably_stale)
        scene.tables.get(scene.ref)
        catalog.report("8")

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert result.table is not None
        assert result.table.version_id == "8"
        assert scene.state.rows(scene.ref) == [
            provably_stale.with_status(ChangeStatus.SUPERSEDED)
        ]


class TestResumeAfterTheTableVanished:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)
        self.catalog = SwappableCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)
        self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.crash_at(AFTER_UPDATE, INVENTORY_WITH_QUANTITY)
        (self.interrupted,) = self.scene.changes()
        self.scene.tables.get(self.scene.ref)
        self.catalog.drop_every_table()

    def test_announces_the_missing_table_when_bootstrap_is_not_allowed(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.TABLE_MISSING
        assert result.table is None
        assert result.events == (
            SchemaQuarantined.table_missing(
                self.scene.ref, self.scene.sample, self.scene.lake.clock.now()
            ),
        )
        assert self.scene.state.rows(self.scene.ref) == [self.interrupted]

    def test_creates_the_table_again_when_bootstrap_is_allowed(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        created = self.catalog.get_table(self.scene.ref)
        assert result.decision is CommitDecision.CREATED
        assert created is not None
        assert created.schema == INVENTORY_WITH_QUANTITY
        assert result.table == created
        assert self.scene.event_ids_of(result) == [
            self.scene.event_id_of(self.scene.bootstrap_id(INVENTORY_WITH_QUANTITY))
        ]


class TestResumeAfterAnotherDeploymentTookTheTable:
    def test_reports_not_owned_instead_of_replaying_the_interrupted_change(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        catalog = SwappableCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)
        scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        scene.tables.get(scene.ref)
        rival = Lake.create()
        rival.create_table(scene.contract, INVENTORY_SCHEMA, owner="rival-prod")
        catalog.swap_to(rival.catalog)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.NOT_OWNED
        assert result.events == ()


class TestWriteAheadNeverReopensAnAppliedChange:
    @pytest.mark.parametrize("status", NEVER_REOPENED_STATUSES)
    def test_settles_a_cached_miss_against_the_table_that_exists(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        scene.tables.get(scene.ref)
        existing = scene.create_table(INVENTORY_SCHEMA)
        settled = scene.bootstrap_record(
            INVENTORY_SCHEMA,
            status=status,
            created_at=NOW - EARLIER,
            target=INVENTORY_SCHEMA,
        )
        scene.state.seed(settled)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert result.table == existing
        assert scene.state.rows(scene.ref) == [settled]
        assert scene.state.recorded == []
        assert scene.plan.calls_to(PortCall.CATALOG_CREATE_TABLE) == 0

    @pytest.mark.parametrize("status", NEVER_REOPENED_STATUSES)
    def test_settles_a_stale_evolution_against_the_table_that_already_has_it(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table(INVENTORY_SCHEMA)
        scene.tables.get(scene.ref)
        moved = scene.apply_elsewhere(INVENTORY_WITH_QUANTITY)
        settled = scene.record(
            scene.change_id(INVENTORY_WITH_QUANTITY, before),
            INVENTORY_WITH_QUANTITY,
            status=status,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            created_at=NOW - EARLIER,
            base_version_id=before.version_id,
            target=INVENTORY_WITH_QUANTITY,
        )
        scene.state.seed(settled)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert result.table == moved
        assert scene.state.rows(scene.ref) == [settled]
        assert scene.state.recorded == []
        assert scene.plan.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == 0


class TestBootstrapAfterTheTableWasDroppedOutsideCrawlio:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)
        self.scene.confirm(self.scene.commit(INVENTORY_SCHEMA))
        (self.applied,) = self.scene.changes(ChangeStatus.APPLIED)
        self.scene.lake.clock.advance(LATER)
        self.scene.drop_table_outside_crawlio()

    def assert_created_again(self, result: SchemaCommit) -> None:
        created = self.scene.table()
        (changed,) = schema_changed_events(result)
        assert result.decision is CommitDecision.CREATED
        assert changed.cause is SchemaChangeCause.BOOTSTRAP
        assert changed.event_id == self.scene.event_id_of(self.applied.id)
        assert created is not None
        assert created.schema == INVENTORY_SCHEMA
        assert result.table == created
        assert self.scene.changes() == [self.applied.with_status(ChangeStatus.APPLYING)]

    def test_creates_the_table_again_when_the_cache_still_shows_it_missing(
        self,
    ) -> None:
        assert self.scene.tables.refresh(self.scene.ref) is None

        self.assert_created_again(self.scene.commit(INVENTORY_SCHEMA))

    def test_creates_the_table_again_in_a_fresh_invocation(self) -> None:
        self.scene.start_new_invocation()

        self.assert_created_again(self.scene.commit(INVENTORY_SCHEMA))

    def test_marks_the_recreated_table_applied_once_its_event_is_confirmed(
        self,
    ) -> None:
        self.scene.start_new_invocation()
        result = self.scene.commit(INVENTORY_SCHEMA)
        assert self.scene.changes(ChangeStatus.APPLYING) == [
            self.applied.with_status(ChangeStatus.APPLYING)
        ]

        self.scene.confirm(result)

        assert self.scene.changes() == [self.applied]

    @pytest.mark.parametrize("status", NEVER_REOPENED_STATUSES)
    def test_creates_the_table_again_for_a_creation_recorded_as_settled(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        settled = scene.bootstrap_record(
            INVENTORY_SCHEMA,
            status=status,
            created_at=NOW - EARLIER,
            target=INVENTORY_SCHEMA,
        )
        scene.state.seed(settled)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert scene.event_ids_of(result) == [scene.event_id_of(settled.id)]
        assert scene.changes() == [settled.with_status(ChangeStatus.APPLYING)]


class TestEvolutionAfterTheTableWasRecreatedAtTheSameVersion:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.before = self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.confirm(self.scene.commit(INVENTORY_WITH_QUANTITY))
        (self.applied,) = self.scene.changes(ChangeStatus.APPLIED)
        self.scene.lake.clock.advance(LATER)
        self.scene.drop_table_outside_crawlio()
        self.recreated = self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.start_new_invocation()

    def assert_applied_again(self, result: SchemaCommit) -> None:
        evolved = self.scene.table()
        assert self.recreated.version_id == self.before.version_id
        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [
            self.scene.event_id_of(self.applied.id)
        ]
        assert evolved is not None
        assert evolved.schema == INVENTORY_WITH_QUANTITY
        assert result.table == evolved
        assert self.scene.changes() == [self.applied.with_status(ChangeStatus.APPLYING)]

    def test_applies_the_change_again_in_a_fresh_invocation(self) -> None:
        self.assert_applied_again(self.scene.commit(INVENTORY_WITH_QUANTITY))

    def test_applies_the_change_again_when_the_cache_holds_the_recreated_table(
        self,
    ) -> None:
        self.scene.tables.get(self.scene.ref)

        self.assert_applied_again(self.scene.commit(INVENTORY_WITH_QUANTITY))

    @pytest.mark.parametrize("status", NEVER_REOPENED_STATUSES)
    def test_applies_again_an_evolution_recorded_as_settled(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table(INVENTORY_SCHEMA)
        settled = scene.record(
            scene.change_id(INVENTORY_WITH_QUANTITY, before),
            INVENTORY_WITH_QUANTITY,
            status=status,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            created_at=NOW - EARLIER,
            base_version_id=before.version_id,
            target=INVENTORY_WITH_QUANTITY,
        )
        scene.state.seed(settled)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.event_ids_of(result) == [scene.event_id_of(settled.id)]
        assert scene.changes() == [settled.with_status(ChangeStatus.APPLYING)]


class TestRecordDescribesWhatIsWritten:
    def setup_method(self) -> None:
        self.scene = Scene(PROPOSE_ADDED_FIELDS)
        self.before = self.scene.create_table(DETAILS_SCHEMA)
        self.scene.crash_at(BEFORE_UPDATE, DETAILS_WITH_SIZE_AND_QUANTITY)
        (self.first,) = self.scene.changes()
        self.scene.lake.clock.advance(LATER)

    def retry_with_both_additions(self) -> SchemaCommit:
        return self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY, ADDITIVE)

    def test_starts_from_a_record_that_targets_only_the_column(self) -> None:
        assert self.first.status is ChangeStatus.APPLYING
        assert self.first.target_fingerprint == DETAILS_WITH_QUANTITY.fingerprint()
        assert self.first.base_version_id == self.before.version_id

    def test_emits_exactly_the_changes_of_the_schema_the_catalog_now_holds(
        self,
    ) -> None:
        result = self.retry_with_both_additions()

        table = self.scene.table()
        (changed,) = schema_changed_events(result)
        assert table is not None
        assert table.schema == DETAILS_WITH_SIZE_AND_QUANTITY
        assert {change.path for change in changed.changes} == ADDED_PATHS
        assert changed.fingerprint == table.schema.fingerprint()
        assert changed.previous_fingerprint == DETAILS_SCHEMA.fingerprint()

    def test_records_the_target_the_catalog_holds_after_the_write(self) -> None:
        self.retry_with_both_additions()

        table = self.scene.table()
        (row,) = self.scene.changes()
        assert table is not None
        assert row.target_fingerprint == table.schema.fingerprint()
        assert {resolved.change.path for resolved in row.changes} == ADDED_PATHS

    def test_rewrites_the_same_row_keeping_its_original_creation_time(self) -> None:
        result = self.retry_with_both_additions()
        self.scene.confirm(result)

        (row,) = self.scene.changes()
        assert row.id == self.first.id
        assert row.status is ChangeStatus.APPLIED
        assert row.created_at == self.first.created_at
        assert row.base_version_id == self.before.version_id
        assert row.previous_snapshot == InlineSnapshot.of(self.before.snapshot)
        assert self.scene.event_ids_of(result) == [
            self.scene.event_id_of(self.first.id)
        ]

    def test_leaves_the_old_record_alone_when_the_catalog_moved_on_meanwhile(
        self,
    ) -> None:
        self.scene.tables.get(self.scene.ref)
        self.scene.apply_elsewhere(DETAILS_WITH_PRICE)

        result = self.retry_with_both_additions()

        table = self.scene.table()
        (changed,) = schema_changed_events(result)
        rewritten = [row for row in self.scene.changes() if row.id != self.first.id]
        assert self.first in self.scene.changes(ChangeStatus.APPLYING)
        assert table is not None
        assert {column.name for column in table.schema.columns} == {
            "id",
            "details",
            "price",
            "quantity",
        }
        assert {change.path for change in changed.changes} == ADDED_PATHS
        assert [row.target_fingerprint for row in rewritten] == [
            table.schema.fingerprint()
        ]


class TestWriteAheadReusesWhatItCannotCompare:
    @pytest.mark.parametrize(
        ("has_base", "has_target"),
        [
            pytest.param(True, False, id="without-target"),
            pytest.param(False, True, id="without-base"),
            pytest.param(False, False, id="without-either"),
        ],
    )
    def test_reuses_an_applying_evolution_with_an_unknown_base_or_target(
        self, has_base: bool, has_target: bool
    ) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table(INVENTORY_SCHEMA)
        older = scene.record(
            scene.change_id(INVENTORY_WITH_QUANTITY, before),
            INVENTORY_WITH_QUANTITY,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            created_at=NOW - EARLIER,
            base_version_id=before.version_id if has_base else None,
            target=INVENTORY_WITH_PRICE if has_target else None,
        )
        scene.state.seed(older)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        table = scene.table()
        assert result.decision is CommitDecision.EVOLVED
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert scene.event_ids_of(result) == [scene.event_id_of(older.id)]
        assert scene.state.rows(scene.ref) == [older]
        assert scene.state.recorded == []

    def test_reuses_an_applying_creation_whatever_target_it_carries(self) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        older: ChangeRecord = scene.bootstrap_record(
            INVENTORY_SCHEMA, created_at=NOW - EARLIER, target=INVENTORY_WITH_PRICE
        )
        scene.state.seed(older)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert scene.event_ids_of(result) == [scene.event_id_of(older.id)]
        assert scene.state.rows(scene.ref) == [older]
        assert scene.state.recorded == []
