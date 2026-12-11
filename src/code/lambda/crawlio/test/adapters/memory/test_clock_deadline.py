from datetime import UTC, datetime, timedelta, timezone

import pytest
from crawlio.adapters.memory.clock import ClockError, ManualClock
from crawlio.adapters.memory.deadline import ClockDeadline
from crawlio.ports.deadline import InvocationDeadline

from ...contracts.invocation_deadline_contract import InvocationDeadlineContract

START = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
NAIVE_END = datetime(2026, 10, 27, 14, 40)
NO_TIME = timedelta(0)
ONE_SECOND = timedelta(seconds=1)
FIVE_MINUTES = timedelta(minutes=5)
TEN_MINUTES = timedelta(minutes=10)
EASTERN = timezone(timedelta(hours=-5))


class TestClockDeadlineContract(InvocationDeadlineContract):
    @pytest.fixture
    def deadline_with_time_left(self) -> InvocationDeadline:
        return ClockDeadline(ManualClock(START), START + TEN_MINUTES)

    @pytest.fixture
    def expired_deadline(self) -> InvocationDeadline:
        return ClockDeadline(ManualClock(START), START - ONE_SECOND)


class TestClockDeadline:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)
        self.deadline = ClockDeadline(self.clock, START + TEN_MINUTES)

    def test_remaining_time_is_the_distance_to_the_end(self) -> None:
        assert self.deadline.remaining() == TEN_MINUTES

    def test_remaining_time_shrinks_as_the_clock_advances(self) -> None:
        self.clock.advance(FIVE_MINUTES)

        assert self.deadline.remaining() == FIVE_MINUTES

    def test_remaining_time_follows_every_advance(self) -> None:
        self.clock.advance(FIVE_MINUTES)
        self.clock.advance(ONE_SECOND)

        assert self.deadline.remaining() == FIVE_MINUTES - ONE_SECOND

    def test_remaining_time_is_zero_exactly_at_the_end(self) -> None:
        self.clock.advance(TEN_MINUTES)

        assert self.deadline.remaining() == NO_TIME

    def test_remaining_time_is_one_second_just_before_the_end(self) -> None:
        self.clock.advance(TEN_MINUTES - ONE_SECOND)

        assert self.deadline.remaining() == ONE_SECOND

    def test_remaining_time_stays_zero_after_the_end(self) -> None:
        self.clock.advance(TEN_MINUTES + FIVE_MINUTES)

        assert self.deadline.remaining() == NO_TIME

    def test_remaining_time_grows_when_the_clock_is_set_back(self) -> None:
        self.clock.advance(FIVE_MINUTES)
        self.clock.set(START)

        assert self.deadline.remaining() == TEN_MINUTES

    def test_does_not_change_the_clock_it_reads(self) -> None:
        self.deadline.remaining()

        assert self.clock.now() == START

    def test_measures_an_end_given_in_another_utc_offset(self) -> None:
        end_in_eastern_time = (START + TEN_MINUTES).astimezone(EASTERN)

        deadline = ClockDeadline(self.clock, end_in_eastern_time)

        assert deadline.remaining() == TEN_MINUTES

    def test_measures_against_a_clock_in_another_utc_offset(self) -> None:
        clock_in_eastern_time = ManualClock(START.astimezone(EASTERN))

        deadline = ClockDeadline(clock_in_eastern_time, START + TEN_MINUTES)

        assert deadline.remaining() == TEN_MINUTES

    def test_rejects_a_naive_end(self) -> None:
        with pytest.raises(ClockError):
            ClockDeadline(self.clock, NAIVE_END)
