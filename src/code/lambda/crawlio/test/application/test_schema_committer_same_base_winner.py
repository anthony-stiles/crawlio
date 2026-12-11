from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum

import pytest
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import SchemaChanged
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeStatus
from crawlio.ports.catalog import Catalog, CatalogConflict

from .application_fixtures import (
    ADDITIVE,
    DEPLOYMENT,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .refresh_fixtures import INVENTORY_WITH_PRICE, INVENTORY_WITH_WEIGHT
from .schema_committer_fixtures import (
    CrashingCatalog,
    DelegatingCatalog,
    Scene,
    SimulatedCrash,
    change_ids_of,
    schema_changed_event_ids_of,
)

ONE_MINUTE = timedelta(minutes=1)
WON_AND_LOST = Counter({ChangeStatus.APPLIED: 1, ChangeStatus.SUPERSEDED: 1})
Evolve = Callable[[Scene, SchemaCommitter], SchemaCommit]


class Interruption(Enum):
    CONFLICT = "conflict"
    CRASH = "crash"


EVERY_INTERRUPTION = pytest.mark.parametrize(
    "interruption", list(Interruption), ids=lambda interruption: interruption.value
)


class AWinnerLandsFirst(DelegatingCatalog):
    def __init__(
        self, inner: Catalog, lands: Callable[[], None], then_fails: Exception
    ) -> None:
        super().__init__(inner)
        self._lands = lands
        self._then_fails = then_fails
        self._is_winner_pending = True

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if not self._is_winner_pending:
            super().update_schema(table, schema, change_id=change_id)
            return
        self._is_winner_pending = False
        self._lands()
        raise self._then_fails


def ingest(
    scene: Scene, committer: SchemaCommitter, evidence: Schema = INVENTORY_WITH_QUANTITY
) -> SchemaCommit:
    return committer.commit(scene.contract, evidence, scene.sample)


def refresh(
    scene: Scene, committer: SchemaCommitter, evidence: Schema = INVENTORY_WITH_QUANTITY
) -> SchemaCommit:
    return committer.refresh(scene.contract, evidence, scene.sample)


def committer_of_another_invocation(scene: Scene) -> SchemaCommitter:
    owned = scene.lake.owned

    return SchemaCommitter(
        owned,
        TableCache(owned),
        scene.lake.state,
        scene.lake.archive,
        scene.lake.clock,
    )


def failure_of(interruption: Interruption, ref: TableRef) -> Exception:
    if interruption is Interruption.CONFLICT:
        return CatalogConflict(ref)

    return SimulatedCrash()


def schema_changed_in(results: tuple[SchemaCommit, ...]) -> list[SchemaChanged]:
    return [
        event
        for result in results
        for event in result.events
        if isinstance(event, SchemaChanged)
    ]


def statuses_of(scene: Scene) -> Counter[ChangeStatus]:
    return Counter(change.status for change in scene.changes())


def version_of(scene: Scene) -> str | None:
    table = scene.table()
    assert table is not None

    return table.version_id


@dataclass
class LostRace:
    scene: Scene
    loser_result: SchemaCommit | None


def run_race(winner: Evolve, loser: Evolve, interruption: Interruption) -> LostRace:
    scene = Scene(table_contract(evolution=ADDITIVE))
    scene.create_table()

    def winner_lands() -> None:
        committer = committer_of_another_invocation(scene)
        result = winner(scene, committer)
        committer.confirm_delivered(scene.ref, schema_changed_event_ids_of(result))

    scene.use_catalog(
        AWinnerLandsFirst(
            scene.lake.catalog, winner_lands, failure_of(interruption, scene.ref)
        )
    )
    loser_result: SchemaCommit | None = None
    if interruption is Interruption.CRASH:
        with pytest.raises(SimulatedCrash):
            loser(scene, scene.committer)
    else:
        loser_result = loser(scene, scene.committer)
    scene.use_catalog(scene.lake.catalog)

    return LostRace(scene, loser_result)


class TestAnIngestWinsTheBaseOfARefresh:
    @EVERY_INTERRUPTION
    def test_leaves_the_table_at_the_one_version_the_ingest_wrote(
        self, interruption: Interruption
    ) -> None:
        race = run_race(ingest, refresh, interruption)

        assert version_of(race.scene) == "2"
        table = race.scene.table()
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY

    @EVERY_INTERRUPTION
    def test_resumes_no_refresh_that_would_publish_a_second_schema_change(
        self, interruption: Interruption
    ) -> None:
        race = run_race(ingest, refresh, interruption)

        resumed = race.scene.committer.resume_refreshes(race.scene.contract)

        assert schema_changed_in(resumed) == []

    @EVERY_INTERRUPTION
    def test_supersedes_the_interrupted_refresh_when_it_is_resumed(
        self, interruption: Interruption
    ) -> None:
        race = run_race(ingest, refresh, interruption)

        race.scene.committer.resume_refreshes(race.scene.contract)

        assert statuses_of(race.scene) == WON_AND_LOST

    @EVERY_INTERRUPTION
    def test_reports_the_same_refresh_unchanged_without_events_when_it_runs_again(
        self, interruption: Interruption
    ) -> None:
        race = run_race(ingest, refresh, interruption)

        again = refresh(race.scene, race.scene.committer)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()

    @EVERY_INTERRUPTION
    def test_supersedes_the_interrupted_refresh_when_it_runs_again(
        self, interruption: Interruption
    ) -> None:
        race = run_race(ingest, refresh, interruption)

        refresh(race.scene, race.scene.committer)

        assert statuses_of(race.scene) == WON_AND_LOST

    def test_reports_the_refresh_that_lost_the_conflict_unchanged_without_events(
        self,
    ) -> None:
        race = run_race(ingest, refresh, Interruption.CONFLICT)

        assert race.loser_result is not None
        assert race.loser_result.decision is CommitDecision.UNCHANGED
        assert race.loser_result.events == ()

    def test_supersedes_the_refresh_that_lost_the_conflict_before_anything_resumes(
        self,
    ) -> None:
        race = run_race(ingest, refresh, Interruption.CONFLICT)

        assert statuses_of(race.scene) == WON_AND_LOST


class TestARefreshWinsTheBaseOfAnIngest:
    @EVERY_INTERRUPTION
    def test_leaves_the_table_at_the_one_version_the_refresh_wrote(
        self, interruption: Interruption
    ) -> None:
        race = run_race(refresh, ingest, interruption)

        assert version_of(race.scene) == "2"
        table = race.scene.table()
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY

    @EVERY_INTERRUPTION
    def test_reports_the_same_evidence_unchanged_without_events_when_it_returns(
        self, interruption: Interruption
    ) -> None:
        race = run_race(refresh, ingest, interruption)

        again = ingest(race.scene, race.scene.committer)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()

    @EVERY_INTERRUPTION
    def test_supersedes_the_interrupted_ingest_when_the_evidence_returns(
        self, interruption: Interruption
    ) -> None:
        race = run_race(refresh, ingest, interruption)

        ingest(race.scene, race.scene.committer)

        assert statuses_of(race.scene) == WON_AND_LOST

    def test_reports_the_ingest_that_lost_the_conflict_unchanged_without_events(
        self,
    ) -> None:
        race = run_race(refresh, ingest, Interruption.CONFLICT)

        assert race.loser_result is not None
        assert race.loser_result.decision is CommitDecision.UNCHANGED
        assert race.loser_result.events == ()

    def test_supersedes_the_ingest_that_lost_the_conflict_before_anything_returns(
        self,
    ) -> None:
        race = run_race(refresh, ingest, Interruption.CONFLICT)

        assert statuses_of(race.scene) == WON_AND_LOST


class TestAnIngestWinsTheBaseOfAnotherIngestObservation:
    @EVERY_INTERRUPTION
    def test_still_reports_the_loser_unchanged_when_its_evidence_returns(
        self, interruption: Interruption
    ) -> None:
        race = run_race(ingest, ingest, interruption)

        again = ingest(race.scene, race.scene.committer)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()
        assert statuses_of(race.scene) == Counter({ChangeStatus.APPLIED: 1})


class TestAStaleBaseIntentStagedAfterTheNewerBase:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        stale_owned = OwnedCatalog(
            CrashingCatalog(self.scene.lake.catalog, writes_before_crashing=False),
            DEPLOYMENT,
        )
        stale_tables = TableCache(stale_owned)
        stale_tables.get(self.scene.ref)
        self.stale = SchemaCommitter(
            stale_owned,
            stale_tables,
            self.scene.lake.state,
            self.scene.lake.archive,
            self.scene.lake.clock,
        )
        self.first_winner = self.scene.commit(INVENTORY_WITH_WEIGHT)
        self.scene.confirm(self.first_winner)
        self.newer = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.lake.clock.advance(ONE_MINUTE)
        with pytest.raises(SimulatedCrash):
            ingest(self.scene, self.stale)
        self.scene.confirm(self.newer)
        self.scene.start_new_invocation()

    def test_starts_with_the_stale_intent_staged_after_the_newer_one(self) -> None:
        stale_intents = [
            change
            for change in self.scene.changes()
            if change.status is ChangeStatus.APPLYING
        ]
        newer_change = next(
            change
            for change in self.scene.changes()
            if change.id in change_ids_of(self.newer)
        )

        [stale] = stale_intents
        assert stale.base_version_id == "1"
        assert newer_change.base_version_id == "2"
        assert stale.created_at > newer_change.created_at
        assert version_of(self.scene) == "3"

    def test_reports_the_evidence_unchanged_without_events_when_it_returns(
        self,
    ) -> None:
        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()

    def test_supersedes_the_stale_intent_instead_of_replaying_it(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert statuses_of(self.scene) == Counter(
            {ChangeStatus.APPLIED: 2, ChangeStatus.SUPERSEDED: 1}
        )

    def test_keeps_the_table_at_the_version_the_newer_change_wrote(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert version_of(self.scene) == "3"


class TestAnInterruptedWriterIsStillReplayedOnceByAnotherInvocation:
    def test_replays_an_ingest_under_the_id_it_staged_and_then_nothing(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.crash_during_update(INVENTORY_WITH_QUANTITY, writes_before_crashing=True)
        [interrupted] = scene.changes()

        resumed = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.confirm(resumed)
        scene.start_new_invocation()
        later = scene.commit(INVENTORY_WITH_QUANTITY)

        assert resumed.decision is CommitDecision.EVOLVED
        assert change_ids_of(resumed) == [interrupted.id]
        assert later.decision is CommitDecision.UNCHANGED
        assert later.events == ()
        assert statuses_of(scene) == Counter({ChangeStatus.APPLIED: 1})

    def test_replays_a_refresh_under_the_id_it_staged_and_then_nothing(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.use_catalog(
            CrashingCatalog(scene.lake.catalog, writes_before_crashing=True)
        )
        with pytest.raises(SimulatedCrash):
            refresh(scene, scene.committer)
        scene.use_catalog(scene.lake.catalog)
        [interrupted] = scene.changes()

        resumed = scene.committer.resume_refreshes(scene.contract)
        for result in resumed:
            scene.confirm(result)
        scene.start_new_invocation()
        later = scene.committer.resume_refreshes(scene.contract)

        assert [change_ids_of(result) for result in resumed] == [[interrupted.id]]
        assert later == ()
        assert statuses_of(scene) == Counter({ChangeStatus.APPLIED: 1})

    def test_replays_a_refresh_after_an_ingest_landed_on_the_version_it_wrote(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.use_catalog(
            CrashingCatalog(scene.lake.catalog, writes_before_crashing=True)
        )
        with pytest.raises(SimulatedCrash):
            refresh(scene, scene.committer)
        scene.use_catalog(scene.lake.catalog)
        scene.lake.clock.advance(ONE_MINUTE)
        later = ingest(scene, scene.committer, INVENTORY_WITH_PRICE)
        scene.confirm(later)
        scene.start_new_invocation()

        resumed = scene.committer.resume_refreshes(scene.contract)

        assert len(schema_changed_in(resumed)) == 1
