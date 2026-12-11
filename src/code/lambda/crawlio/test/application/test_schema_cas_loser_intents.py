from collections import Counter
from datetime import timedelta

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import EventType, SchemaChanged
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.ports.catalog import Catalog

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .refresh_fixtures import (
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_WEIGHT,
    PRICE_FILE,
    RefreshScene,
)
from .schema_committer_fixtures import (
    RecordingStateStore,
    RivalWinsCatalog,
    Scene,
)

ONE_MINUTE = timedelta(minutes=1)
SAME_OR_NEW_INVOCATION = pytest.mark.parametrize(
    "new_invocation", [False, True], ids=["same", "new"]
)
LOST_AND_LANDED = Counter({ChangeStatus.APPLIED: 1, ChangeStatus.SUPERSEDED: 1})
LOST_UNRESOLVED = Counter({ChangeStatus.APPLIED: 1, ChangeStatus.APPLYING: 1})


class RivalWinsAfterTheClockMoves(RivalWinsCatalog):
    def __init__(
        self, inner: Catalog, rival_schema: Schema, clock: ManualClock
    ) -> None:
        super().__init__(inner, rival_schema)
        self._clock = clock
        self._has_moved_the_clock = False

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if not self._has_moved_the_clock:
            self._has_moved_the_clock = True
            self._clock.advance(ONE_MINUTE)
        super().update_schema(table, schema, change_id=change_id)


class StateThatLosesSupersedeWrites(RecordingStateStore):
    def __init__(self, inner: InMemoryStateStore) -> None:
        super().__init__(inner)
        self.is_losing_supersedes = True

    def record_change(self, change: ChangeRecord) -> None:
        if self.is_losing_supersedes and change.status is ChangeStatus.SUPERSEDED:
            return
        super().record_change(change)

    def add_change(self, change: ChangeRecord) -> bool:
        if self.is_losing_supersedes and change.status is ChangeStatus.SUPERSEDED:
            return True

        return super().add_change(change)


class InMemoryStateThatLosesSupersedeWrites(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.is_losing_supersedes = True

    def record_change(self, change: ChangeRecord) -> None:
        if self.is_losing_supersedes and change.status is ChangeStatus.SUPERSEDED:
            return
        super().record_change(change)

    def add_change(self, change: ChangeRecord) -> bool:
        if self.is_losing_supersedes and change.status is ChangeStatus.SUPERSEDED:
            return True

        return super().add_change(change)


def statuses_of(scene: Scene | RefreshScene) -> Counter[ChangeStatus]:
    return Counter(change.status for change in scene.changes())


def schema_names_of(scene: Scene | RefreshScene) -> tuple[str, ...]:
    table = scene.table()
    assert table is not None

    return table.schema.names


def schema_changed_in(events: tuple[object, ...]) -> list[SchemaChanged]:
    return [event for event in events if isinstance(event, SchemaChanged)]


class TestIngestThatLostTheCatalogRaceLeavesNothingToReplay:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        self.scene.use_catalog(
            RivalWinsAfterTheClockMoves(
                self.scene.lake.catalog, INVENTORY_WITH_WEIGHT, self.scene.lake.clock
            )
        )
        self.landed = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(self.landed)

    def start_again(self, new_invocation: bool) -> None:
        if new_invocation:
            self.scene.start_new_invocation()

    def test_starts_with_the_retry_landed_on_top_of_the_rivals_column(self) -> None:
        assert self.landed.decision is CommitDecision.EVOLVED
        assert len(schema_changed_in(self.landed.events)) == 1
        assert schema_names_of(self.scene) == ("id", "name", "weight", "quantity")

    def test_marks_the_lost_attempt_superseded_once_the_retry_landed(self) -> None:
        assert statuses_of(self.scene) == LOST_AND_LANDED

    @SAME_OR_NEW_INVOCATION
    def test_commits_nothing_and_publishes_nothing_when_the_same_evidence_returns(
        self, new_invocation: bool
    ) -> None:
        self.start_again(new_invocation)

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()

    @SAME_OR_NEW_INVOCATION
    def test_keeps_the_lost_attempt_superseded_after_the_evidence_returns(
        self, new_invocation: bool
    ) -> None:
        self.start_again(new_invocation)

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert statuses_of(self.scene) == LOST_AND_LANDED


class TestIngestThatLostTheRaceBeforeTheSupersedeWasWritten:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        self.state = StateThatLosesSupersedeWrites(self.scene.lake.state)
        self.scene.state = self.state
        self.scene.use_catalog(
            RivalWinsAfterTheClockMoves(
                self.scene.lake.catalog, INVENTORY_WITH_WEIGHT, self.scene.lake.clock
            )
        )
        self.landed = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(self.landed)
        self.state.is_losing_supersedes = False
        self.scene.use_catalog(self.scene.lake.catalog)

    def test_starts_with_the_lost_attempt_still_applying_beside_the_landed_retry(
        self,
    ) -> None:
        assert statuses_of(self.scene) == LOST_UNRESOLVED

    def test_commits_nothing_and_publishes_nothing_when_the_same_evidence_returns(
        self,
    ) -> None:
        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.UNCHANGED
        assert again.events == ()

    def test_supersedes_the_lost_attempt_instead_of_replaying_it(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert statuses_of(self.scene) == LOST_AND_LANDED


class TestIngestThatCrashedAfterWritingIsStillResumedAfterAnotherObservation:
    def test_publishes_the_interrupted_change_once_when_the_same_evidence_returns(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.crash_during_update(INVENTORY_WITH_QUANTITY, writes_before_crashing=True)
        scene.lake.clock.advance(ONE_MINUTE)
        later = scene.commit(INVENTORY_WITH_PRICE)
        scene.confirm(later)
        scene.start_new_invocation()

        resumed = scene.commit(INVENTORY_WITH_QUANTITY)

        assert resumed.decision is CommitDecision.EVOLVED
        assert len(schema_changed_in(resumed.events)) == 1


class TestIngestWithoutARaceLeavesNoSupersededAttempt:
    def test_records_one_applied_change_and_supersedes_nothing(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()

        landed = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.confirm(landed)

        assert statuses_of(scene) == Counter({ChangeStatus.APPLIED: 1})


class TestRefreshThatLostTheCatalogRaceLeavesNothingToReplay:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.price = self.scene.put("price.parquet", PRICE_FILE)
        self.source = self.scene.from_files(self.price)
        self.scene.use_catalog(
            RivalWinsAfterTheClockMoves(
                self.scene.lake.catalog, INVENTORY_WITH_WEIGHT, self.scene.lake.clock
            )
        )
        self.first = self.scene.apply(self.source)

    def start_again(self, new_invocation: bool) -> None:
        if new_invocation:
            self.scene.start_new_invocation()

    def test_starts_with_the_retry_landed_and_delivered_once(self) -> None:
        assert self.first.decision is CommitDecision.EVOLVED
        assert len(self.scene.delivered(EventType.SCHEMA_CHANGED)) == 1
        assert schema_names_of(self.scene) == ("id", "name", "weight", "price")

    def test_marks_the_lost_attempt_superseded_once_the_retry_landed(self) -> None:
        assert statuses_of(self.scene) == LOST_AND_LANDED

    @SAME_OR_NEW_INVOCATION
    def test_reports_the_table_unchanged_when_the_same_files_are_refreshed_again(
        self, new_invocation: bool
    ) -> None:
        self.start_again(new_invocation)

        rerun = self.scene.apply(self.source)

        assert rerun.decision is CommitDecision.UNCHANGED

    @SAME_OR_NEW_INVOCATION
    def test_delivers_no_second_schema_change_on_a_rerun(
        self, new_invocation: bool
    ) -> None:
        self.start_again(new_invocation)

        self.scene.apply(self.source)

        assert len(self.scene.delivered(EventType.SCHEMA_CHANGED)) == 1
        assert len(self.scene.attempted_ids(EventType.SCHEMA_CHANGED)) == 1

    @SAME_OR_NEW_INVOCATION
    def test_keeps_the_lost_attempt_superseded_after_a_rerun(
        self, new_invocation: bool
    ) -> None:
        self.start_again(new_invocation)

        self.scene.apply(self.source)

        assert statuses_of(self.scene) == LOST_AND_LANDED


class TestRefreshThatLostTheRaceBeforeTheSupersedeWasWritten:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.state = InMemoryStateThatLosesSupersedeWrites()
        self.scene.lake.state = self.state
        self.price = self.scene.put("price.parquet", PRICE_FILE)
        self.source = self.scene.from_files(self.price)
        self.scene.use_catalog(
            RivalWinsAfterTheClockMoves(
                self.scene.lake.catalog, INVENTORY_WITH_WEIGHT, self.scene.lake.clock
            )
        )
        self.first = self.scene.apply(self.source)
        self.state.is_losing_supersedes = False
        self.scene.start_new_invocation()

    def test_starts_with_the_lost_attempt_still_applying_beside_the_landed_retry(
        self,
    ) -> None:
        assert statuses_of(self.scene) == LOST_UNRESOLVED

    def test_reports_the_table_unchanged_when_the_same_files_are_refreshed_again(
        self,
    ) -> None:
        rerun = self.scene.apply(self.source)

        assert rerun.decision is CommitDecision.UNCHANGED

    def test_delivers_no_second_schema_change_on_a_rerun(self) -> None:
        self.scene.apply(self.source)

        assert len(self.scene.delivered(EventType.SCHEMA_CHANGED)) == 1
        assert len(self.scene.attempted_ids(EventType.SCHEMA_CHANGED)) == 1

    def test_supersedes_the_lost_attempt_instead_of_replaying_it(self) -> None:
        self.scene.apply(self.source)

        assert statuses_of(self.scene) == LOST_AND_LANDED
