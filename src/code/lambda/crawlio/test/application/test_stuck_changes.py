from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, CrashTiming, PortCall
from crawlio.application.stuck_changes import StuckChanges
from crawlio.domain.identity import TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    DATABASE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
)
from .stale_applying_fixtures import (
    IGNORING_COLUMN_DIFFERENCES,
    NewestFirstStateStore,
    Scene,
)

AGE = timedelta(hours=1)
ONE_SECOND = timedelta(seconds=1)
ANOTHER_TABLE = TableRef(DATABASE, "rates")
BEFORE_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE)


class TestStuckChanges:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.stuck_changes = StuckChanges(self.scene.state, self.scene.lake.clock)

    def seed(
        self,
        change_id: str,
        age: timedelta,
        status: ChangeStatus = ChangeStatus.APPLYING,
    ) -> ChangeRecord:
        record = self.scene.record(
            change_id, INVENTORY_SCHEMA, status=status, created_at=NOW - age
        )
        self.scene.state.seed(record)

        return record

    def test_reports_an_applying_change_older_than_an_hour(self) -> None:
        stuck = self.seed("stuck-change", AGE + ONE_SECOND)

        assert self.stuck_changes.of(self.scene.ref) == (stuck,)

    def test_does_not_report_a_change_of_exactly_an_hour(self) -> None:
        self.seed("boundary-change", AGE)

        assert self.stuck_changes.of(self.scene.ref) == ()

    def test_does_not_report_a_change_younger_than_an_hour(self) -> None:
        self.seed("fresh-change", AGE - ONE_SECOND)

        assert self.stuck_changes.of(self.scene.ref) == ()

    @pytest.mark.parametrize(
        "status",
        [status for status in ChangeStatus if status is not ChangeStatus.APPLYING],
    )
    def test_does_not_report_a_change_that_is_not_applying(
        self, status: ChangeStatus
    ) -> None:
        self.seed("settled-change", timedelta(days=2), status)

        assert self.stuck_changes.of(self.scene.ref) == ()

    def test_reports_the_oldest_change_first(self) -> None:
        newest = self.seed("newest-change", timedelta(hours=2))
        oldest = self.seed("oldest-change", timedelta(days=3))
        middle = self.seed("middle-change", timedelta(hours=9))

        assert self.stuck_changes.of(self.scene.ref) == (oldest, middle, newest)

    def test_reports_only_the_changes_of_the_asked_table(self) -> None:
        mine = self.seed("my-change", timedelta(hours=2))
        elsewhere = self.scene.record(
            "other-table-change", INVENTORY_SCHEMA, created_at=NOW - timedelta(days=1)
        )
        self.scene.state.seed(replace(elsewhere, table=ANOTHER_TABLE))

        assert self.stuck_changes.of(self.scene.ref) == (mine,)

    def test_leaves_every_record_as_it_was(self) -> None:
        self.seed("stuck-change", timedelta(hours=2))
        self.seed("fresh-change", timedelta(minutes=1))
        before = self.scene.state.rows(self.scene.ref)

        self.stuck_changes.of(self.scene.ref)

        assert self.scene.state.rows(self.scene.ref) == before
        assert self.scene.state.recorded == []

    def test_counts_age_from_the_clock_at_the_time_of_the_question(self) -> None:
        self.seed("ageing-change", timedelta(minutes=30))
        before = self.stuck_changes.of(self.scene.ref)

        self.scene.lake.clock.advance(timedelta(minutes=31))

        assert before == ()
        assert [change.id for change in self.stuck_changes.of(self.scene.ref)] == [
            "ageing-change"
        ]

    def test_uses_the_given_age_instead_of_an_hour(self) -> None:
        stuck_changes = StuckChanges(
            self.scene.state, self.scene.lake.clock, timedelta(minutes=10)
        )
        stuck = self.seed("short-lived-change", timedelta(minutes=11))
        self.seed("recent-change", timedelta(minutes=10))

        assert stuck_changes.of(self.scene.ref) == (stuck,)

    def test_reports_only_the_applying_changes_among_mixed_statuses_and_ages(
        self,
    ) -> None:
        stuck = self.seed("stuck-change", timedelta(hours=3))
        self.seed("applied-change", timedelta(hours=5), ChangeStatus.APPLIED)
        self.seed("proposed-change", timedelta(hours=6), ChangeStatus.PROPOSED)
        self.seed("superseded-change", timedelta(hours=7), ChangeStatus.SUPERSEDED)
        self.seed("fresh-change", timedelta(minutes=5))
        self.seed("boundary-change", AGE)

        assert self.stuck_changes.of(self.scene.ref) == (stuck,)

    def test_reports_the_oldest_change_first_whatever_order_the_store_lists_them(
        self,
    ) -> None:
        scene = Scene(ADDITIVE, NewestFirstStateStore())
        stuck_changes = StuckChanges(scene.state, scene.lake.clock)
        for name, age in (("older-change", 3), ("newer-change", 2), ("oldest", 9)):
            scene.state.seed(
                scene.record(
                    name, INVENTORY_SCHEMA, created_at=NOW - timedelta(hours=age)
                )
            )

        assert [change.id for change in scene.changes()] == [
            "newer-change",
            "older-change",
            "oldest",
        ]
        assert [change.id for change in stuck_changes.of(scene.ref)] == [
            "oldest",
            "older-change",
            "newer-change",
        ]

    def test_stops_reporting_a_change_once_the_committer_supersedes_it(self) -> None:
        self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        self.scene.lake.clock.advance(AGE + ONE_SECOND)
        (interrupted,) = self.scene.changes()
        before = self.stuck_changes.of(self.scene.ref)

        self.scene.commit(INVENTORY_WITH_QUANTITY, IGNORING_COLUMN_DIFFERENCES)

        assert before == (interrupted,)
        assert self.stuck_changes.of(self.scene.ref) == ()

    def test_keeps_reporting_a_resumed_change_until_its_events_are_confirmed(
        self,
    ) -> None:
        self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        self.scene.lake.clock.advance(AGE + ONE_SECOND)
        (interrupted,) = self.scene.changes()

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)
        replayed = self.stuck_changes.of(self.scene.ref)
        self.scene.confirm(result)

        assert replayed == (interrupted,)
        assert self.stuck_changes.of(self.scene.ref) == ()
