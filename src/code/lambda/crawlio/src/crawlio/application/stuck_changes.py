from datetime import timedelta

from crawlio.application.metrics import MetricName
from crawlio.domain.identity import TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.ports.clock import Clock
from crawlio.ports.state_store import StateStore

STUCK_CHANGES_METRIC = MetricName.STUCK_CHANGES
STUCK_CHANGE_AGE = timedelta(hours=1)


class StuckChanges:
    def __init__(
        self, state: StateStore, clock: Clock, age: timedelta = STUCK_CHANGE_AGE
    ) -> None:
        self._state = state
        self._clock = clock
        self._age = age

    def of(self, table: TableRef) -> tuple[ChangeRecord, ...]:
        stuck_before = self._clock.now() - self._age
        stuck = (
            change
            for change in self._state.changes(table, ChangeStatus.APPLYING)
            if change.created_at < stuck_before
        )

        return tuple(sorted(stuck, key=lambda change: change.created_at))
