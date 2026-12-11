from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, CrashTiming, PortCall
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
)
from .stale_applying_fixtures import (
    IGNORING_COLUMN_DIFFERENCES,
    INVENTORY_WITH_PRICE,
    OTHER_STATUSES,
    NewestFirstStateStore,
    ReportedVersionCatalog,
    Scene,
    VanishingCatalog,
)

BEFORE_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE)
LATER = timedelta(minutes=5)
EARLIER = timedelta(hours=2)
LONG_AGO = timedelta(days=30)
IGNORED = IGNORING_COLUMN_DIFFERENCES


def evolution_record(
    scene: Scene,
    before: CatalogTable,
    change_id: str,
    *,
    created_at: timedelta = timedelta(),
    base_version_id: str | None = None,
    target: Schema | None = None,
) -> ChangeRecord:
    return scene.record(
        change_id,
        INVENTORY_WITH_QUANTITY,
        previous_snapshot=InlineSnapshot.of(before.snapshot),
        created_at=NOW + created_at,
        base_version_id=base_version_id,
        target=target,
    )


def interrupted_evolution() -> tuple[Scene, CatalogTable, ChangeRecord]:
    scene = Scene(ADDITIVE)
    before = scene.create_table(INVENTORY_SCHEMA)
    scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
    (record,) = scene.changes()

    return scene, before, record


class TestSupersededOnProof:
    def setup_method(self) -> None:
        self.scene, self.before, self.record = interrupted_evolution()
        self.superseded = replace(self.record, status=ChangeStatus.SUPERSEDED)

    @pytest.mark.parametrize(
        "policy",
        [pytest.param(MANUAL, id="proposing"), pytest.param(IGNORED, id="ignoring")],
    )
    def test_marks_the_record_superseded_when_the_catalog_never_took_its_target(
        self, policy: EvolutionPolicy
    ) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY, policy)

        assert self.scene.event_ids_of(result) == []
        assert self.scene.state.rows(self.scene.ref) == [self.superseded]

    def test_does_not_replay_a_superseded_record_in_a_later_invocation(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()
        assert self.scene.state.rows(self.scene.ref) == [self.superseded]

    def test_keeps_a_superseded_record_superseded_when_its_event_id_is_confirmed(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        self.scene.committer.confirm_delivered(
            self.scene.ref, [self.scene.event_id_of(self.record.id)]
        )

        assert self.scene.state.rows(self.scene.ref) == [self.superseded]

    def test_supersedes_a_newer_record_and_replays_an_older_resumable_one(
        self,
    ) -> None:
        older = evolution_record(
            self.scene, self.before, "older-change", created_at=-EARLIER
        )
        self.scene.state.seed(older)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(older.id)]
        assert self.scene.state.rows(self.scene.ref) == [older, self.superseded]

    def test_supersedes_an_older_record_and_replays_the_newest_resumable_one(
        self,
    ) -> None:
        newer = evolution_record(
            self.scene, self.before, "newer-change", created_at=LATER
        )
        self.scene.state.seed(newer)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(newer.id)]
        assert self.scene.state.rows(self.scene.ref) == [self.superseded, newer]

    def test_replays_the_newest_resumable_record_among_superseded_and_resumable_ones(
        self,
    ) -> None:
        oldest = evolution_record(
            self.scene, self.before, "oldest-change", created_at=-LONG_AGO
        )
        provably_stale = evolution_record(
            self.scene,
            self.before,
            "stale-change",
            created_at=-EARLIER * 2,
            base_version_id=self.before.version_id,
            target=INVENTORY_WITH_QUANTITY,
        )
        middle = evolution_record(
            self.scene, self.before, "middle-change", created_at=-EARLIER
        )
        for seeded in (oldest, provably_stale, middle):
            self.scene.state.seed(seeded)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(middle.id)]
        assert self.scene.state.rows(self.scene.ref) == [
            oldest,
            replace(provably_stale, status=ChangeStatus.SUPERSEDED),
            middle,
            self.superseded,
        ]

    @pytest.mark.parametrize("status", OTHER_STATUSES)
    def test_leaves_a_settled_record_alone_even_when_it_looks_stale(
        self, status: ChangeStatus
    ) -> None:
        settled = replace(
            evolution_record(
                self.scene,
                self.before,
                "settled-change",
                created_at=-EARLIER,
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            ),
            status=status,
        )
        self.scene.state.seed(settled)

        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert self.scene.state.rows(self.scene.ref) == [settled, self.superseded]


class TestResumedWithoutProof:
    def setup_method(self) -> None:
        self.scene, self.before, self.record = interrupted_evolution()

    def assert_replayed_and_still_applying(self, record: ChangeRecord) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(record.id)]
        assert self.scene.changes(ChangeStatus.APPLYING) == [record]

    def test_replays_a_record_once_the_catalog_moved_to_another_version(self) -> None:
        self.scene.apply_elsewhere(INVENTORY_WITH_PRICE)

        self.assert_replayed_and_still_applying(self.record)

    def test_replays_a_record_whose_target_the_catalog_holds_at_the_same_version(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.use_catalog(ReportedVersionCatalog(scene.lake.catalog, "7"))
        scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        (record,) = scene.changes()
        scene.apply_elsewhere(INVENTORY_WITH_QUANTITY)
        self.scene = scene

        self.assert_replayed_and_still_applying(record)

    @pytest.mark.parametrize(
        ("has_base", "has_target"),
        [
            pytest.param(False, True, id="without-base"),
            pytest.param(True, False, id="without-target"),
            pytest.param(False, False, id="without-either"),
        ],
    )
    def test_replays_a_record_with_an_unknown_base_or_target(
        self, has_base: bool, has_target: bool
    ) -> None:
        older = evolution_record(
            self.scene,
            self.before,
            "older-row",
            created_at=LATER,
            base_version_id=self.before.version_id if has_base else None,
            target=INVENTORY_WITH_QUANTITY if has_target else None,
        )
        self.scene.state.seed(older)
        self.scene.state.seed(replace(self.record, status=ChangeStatus.APPLIED))

        self.assert_replayed_and_still_applying(older)

    def test_replays_a_record_however_old_it_is(self) -> None:
        ancient = evolution_record(
            self.scene, self.before, "ancient-change", created_at=-LONG_AGO
        )
        self.scene.state.seed(ancient)
        self.scene.state.seed(replace(self.record, status=ChangeStatus.APPLIED))

        self.assert_replayed_and_still_applying(ancient)

    def test_leaves_a_record_applying_when_the_table_vanished_on_the_fresh_read(
        self,
    ) -> None:
        catalog = VanishingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(catalog)
        self.scene.tables.get(self.scene.ref)
        catalog.is_vanished = True

        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert self.scene.state.rows(self.scene.ref) == [self.record]

    def test_replays_an_evolution_when_neither_its_base_nor_the_catalog_reports_a_version(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.use_catalog(ReportedVersionCatalog(scene.lake.catalog, None))
        scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        (record,) = scene.changes()
        self.scene = scene

        assert record.base_version_id is None
        self.assert_replayed_and_still_applying(record)

    def test_replays_a_creation_when_neither_its_base_nor_the_catalog_reports_a_version(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.use_catalog(ReportedVersionCatalog(scene.lake.catalog, None))
        scene.create_table(INVENTORY_WITH_QUANTITY)
        creation = scene.bootstrap_record(INVENTORY_SCHEMA, target=INVENTORY_SCHEMA)
        scene.state.seed(creation)

        result = scene.commit(INVENTORY_SCHEMA, IGNORED)

        assert result.decision is CommitDecision.CREATED
        assert scene.state.rows(scene.ref) == [creation]

    def test_ignores_a_cached_table_that_looks_like_the_record_base(self) -> None:
        self.scene.tables.get(self.scene.ref)
        self.scene.apply_elsewhere(INVENTORY_WITH_PRICE)

        self.assert_replayed_and_still_applying(self.record)

    def test_replays_a_creation_whose_table_holds_another_schema(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(INVENTORY_WITH_QUANTITY)
        creation = scene.bootstrap_record(INVENTORY_SCHEMA, target=INVENTORY_SCHEMA)
        scene.state.seed(creation)

        result = scene.commit(INVENTORY_SCHEMA, IGNORED)

        assert result.decision is CommitDecision.CREATED
        assert scene.state.rows(scene.ref) == [creation]


class TestRecordsOfOtherObservations:
    def test_leaves_an_applying_record_of_another_observation_alone(self) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table(INVENTORY_SCHEMA)
        other = scene.record(
            "other-observation",
            INVENTORY_WITH_PRICE,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            base_version_id=before.version_id,
            target=INVENTORY_WITH_PRICE,
        )
        scene.state.seed(other)
        scene.tables.get(scene.ref)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.UNCHANGED
        assert scene.state.rows(scene.ref) == [other]
        assert scene.plan.calls_to(PortCall.CATALOG_GET_TABLE) == 1


class TestFreshRead:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.before = self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.tables.get(self.scene.ref)

    def test_reads_the_table_once_more_however_many_records_match(self) -> None:
        for name, offset in (("first-change", -EARLIER), ("second-change", LATER)):
            self.scene.state.seed(
                evolution_record(
                    self.scene,
                    self.before,
                    name,
                    created_at=offset,
                    base_version_id=self.before.version_id,
                    target=INVENTORY_WITH_QUANTITY,
                )
            )

        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert self.scene.plan.calls_to(PortCall.CATALOG_GET_TABLE) == 2
        assert {row.status for row in self.scene.changes()} == {ChangeStatus.SUPERSEDED}

    def test_does_not_read_the_table_again_without_an_applying_record(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert self.scene.plan.calls_to(PortCall.CATALOG_GET_TABLE) == 1

    def test_leaves_the_cache_holding_the_table_it_read_fresh(self) -> None:
        self.scene.state.seed(
            evolution_record(
                self.scene,
                self.before,
                "cached-change",
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        )
        fresh = self.scene.apply_elsewhere(INVENTORY_WITH_PRICE)

        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)
        reads = self.scene.plan.calls_to(PortCall.CATALOG_GET_TABLE)

        assert fresh.schema == INVENTORY_WITH_PRICE
        assert self.scene.tables.get(self.scene.ref) == fresh
        assert self.scene.plan.calls_to(PortCall.CATALOG_GET_TABLE) == reads


class TestIndependenceFromTheOrderTheStoreLists:
    def test_replays_the_newest_record_when_the_store_lists_the_newest_first(
        self,
    ) -> None:
        scene = Scene(ADDITIVE, NewestFirstStateStore())
        before = scene.create_table(INVENTORY_SCHEMA)
        older = evolution_record(scene, before, "older-change", created_at=-EARLIER)
        newer = evolution_record(scene, before, "newer-change")
        scene.state.seed(older)
        scene.state.seed(newer)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert [row.id for row in scene.changes()] == [newer.id, older.id]
        assert scene.event_ids_of(result) == [scene.event_id_of(newer.id)]


class TestSeveralResumableRecords:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.before = self.scene.create_table(INVENTORY_SCHEMA)
        self.older = evolution_record(
            self.scene, self.before, "older-change", created_at=-EARLIER
        )
        self.newer = evolution_record(self.scene, self.before, "newer-change")
        self.scene.state.seed(self.older)
        self.scene.state.seed(self.newer)

    def test_replays_the_newest_and_leaves_the_older_one_applying(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [
            self.scene.event_id_of(self.newer.id)
        ]
        assert self.scene.state.rows(self.scene.ref) == [self.older, self.newer]

    def test_replays_the_older_one_in_a_later_invocation_once_the_newer_is_confirmed(
        self,
    ) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)
        self.scene.confirm(first)
        self.scene.start_new_invocation()

        second = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)
        self.scene.confirm(second)
        self.scene.start_new_invocation()
        third = self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert self.scene.event_ids_of(second) == [
            self.scene.event_id_of(self.older.id)
        ]
        assert third.decision is CommitDecision.UNCHANGED
        assert [row.status for row in self.scene.changes()] == [
            ChangeStatus.APPLIED,
            ChangeStatus.APPLIED,
        ]


class TestSupersededRowIsReusedByTheSameChange:
    def test_evolves_again_on_the_superseded_row_once_the_policy_allows_it(
        self,
    ) -> None:
        scene, _, record = interrupted_evolution()
        scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)
        scene.start_new_invocation()
        scene.lake.clock.advance(LATER)

        result = scene.commit(INVENTORY_WITH_QUANTITY, ADDITIVE)
        scene.confirm(result)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.event_ids_of(result) == [scene.event_id_of(record.id)]
        assert scene.state.rows(scene.ref) == [
            replace(record, status=ChangeStatus.APPLIED)
        ]
        assert scene.state.remembered == [INVENTORY_WITH_QUANTITY.fingerprint()]
