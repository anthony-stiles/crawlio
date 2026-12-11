from datetime import UTC, datetime, timedelta, timezone

import pytest
from crawlio.adapters.memory.clock import ClockError, ManualClock
from crawlio.ports.clock import Clock

from ...contracts.clock_contract import ClockContract

START = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
NAIVE_MOMENT = datetime(2026, 10, 27, 14, 30)
NO_DURATION = timedelta(0)
FIVE_MINUTES = timedelta(minutes=5)
TEN_MINUTES = timedelta(minutes=10)
EASTERN = timezone(timedelta(hours=-5))
MOMENTS_TO_JUMP_TO = [
    pytest.param(START + timedelta(days=1), id="later"),
    pytest.param(START - timedelta(days=1), id="earlier"),
    pytest.param(datetime(2027, 1, 1, 9, 0, tzinfo=EASTERN), id="other-offset"),
]


class TestInMemoryClock(ClockContract):
    @pytest.fixture
    def clock(self) -> Clock:
        return ManualClock(START)


class TestManualClock:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)

    def test_starts_at_the_given_moment(self) -> None:
        assert self.clock.now() == START

    def test_does_not_move_on_its_own(self) -> None:
        first = self.clock.now()
        second = self.clock.now()

        assert first == second

    def test_advance_moves_the_clock_forward(self) -> None:
        self.clock.advance(FIVE_MINUTES)

        assert self.clock.now() == START + FIVE_MINUTES

    def test_advancing_by_nothing_keeps_the_moment(self) -> None:
        self.clock.advance(NO_DURATION)

        assert self.clock.now() == START

    def test_advances_accumulate(self) -> None:
        self.clock.advance(FIVE_MINUTES)
        self.clock.advance(TEN_MINUTES)

        assert self.clock.now() == START + FIVE_MINUTES + TEN_MINUTES

    @pytest.mark.parametrize("moment", MOMENTS_TO_JUMP_TO)
    def test_set_jumps_to_any_aware_moment(self, moment: datetime) -> None:
        self.clock.set(moment)

        assert self.clock.now() == moment

    def test_rejects_a_naive_start(self) -> None:
        with pytest.raises(ClockError):
            ManualClock(NAIVE_MOMENT)

    def test_rejects_a_naive_moment_to_set(self) -> None:
        with pytest.raises(ClockError):
            self.clock.set(NAIVE_MOMENT)

    def test_keeps_its_moment_after_rejecting_a_naive_moment(self) -> None:
        with pytest.raises(ClockError):
            self.clock.set(NAIVE_MOMENT)

        assert self.clock.now() == START

    def test_rejects_advancing_by_a_negative_duration(self) -> None:
        with pytest.raises(ClockError):
            self.clock.advance(-FIVE_MINUTES)

    def test_keeps_its_moment_after_rejecting_a_negative_advance(self) -> None:
        with pytest.raises(ClockError):
            self.clock.advance(-FIVE_MINUTES)

        assert self.clock.now() == START
