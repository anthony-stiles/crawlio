from datetime import UTC, datetime, timedelta

import pytest
from crawlio.adapters.aws.lambda_deadline import LambdaContextDeadline
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.deadline import ClockDeadline
from crawlio.handlers.invocation_deadline import (
    NO_DEADLINE,
    CurrentDeadline,
    NoDeadline,
)
from crawlio.ports.deadline import InvocationDeadline

from ..contracts.invocation_deadline_contract import InvocationDeadlineContract
from .lambda_fixtures import CountingLambdaContext, FakeLambdaContext

START = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)
NO_TIME = timedelta(0)
ONE_SECOND = timedelta(seconds=1)
FIVE_MINUTES = timedelta(minutes=5)
TEN_MINUTES = timedelta(minutes=10)
UNLIMITED = timedelta.max
GENEROUS_MILLISECONDS = 300_000
SHORT_MILLISECONDS = 20_000
NO_TIME_LEFT_MILLISECONDS = [
    pytest.param(0, id="zero"),
    pytest.param(-1, id="one-millisecond-over"),
    pytest.param(-900_000, id="a-whole-timeout-over"),
]


class ClockFailure(RuntimeError):
    pass


class FailingDeadline:
    def remaining(self) -> timedelta:
        raise ClockFailure("remaining time unavailable")


class CountingDeadline:
    def __init__(self, time_left: timedelta) -> None:
        self.time_left = time_left
        self.consultations = 0

    def remaining(self) -> timedelta:
        self.consultations += 1

        return self.time_left


def deadline_in(clock: ManualClock, time_left: timedelta) -> InvocationDeadline:
    return ClockDeadline(clock, clock.now() + time_left)


class TestCurrentDeadlineContract(InvocationDeadlineContract):
    @pytest.fixture
    def deadline_with_time_left(self) -> InvocationDeadline:
        current = CurrentDeadline()
        current.begin(deadline_in(ManualClock(START), TEN_MINUTES))

        return current

    @pytest.fixture
    def expired_deadline(self) -> InvocationDeadline:
        current = CurrentDeadline()
        current.begin(deadline_in(ManualClock(START), -ONE_SECOND))

        return current


class TestNoDeadline:
    def test_never_runs_out_of_time(self) -> None:
        assert NoDeadline().remaining() == UNLIMITED

    def test_is_provided_ready_made_for_callers_without_an_invocation(self) -> None:
        assert isinstance(NO_DEADLINE, NoDeadline)
        assert NO_DEADLINE.remaining() == UNLIMITED


class TestCurrentDeadline:
    @pytest.fixture
    def clock(self) -> ManualClock:
        return ManualClock(START)

    @pytest.fixture
    def current(self) -> CurrentDeadline:
        return CurrentDeadline()

    def test_has_unlimited_time_before_any_invocation_begins(
        self, current: CurrentDeadline
    ) -> None:
        assert current.remaining() == UNLIMITED

    def test_reports_the_time_left_of_the_deadline_that_began(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(deadline_in(clock, TEN_MINUTES))

        assert current.remaining() == TEN_MINUTES

    def test_reports_no_time_when_the_deadline_that_began_has_expired(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(deadline_in(clock, NO_TIME))

        assert current.remaining() == NO_TIME

    def test_follows_the_deadline_that_began_as_time_passes(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(deadline_in(clock, TEN_MINUTES))

        clock.advance(FIVE_MINUTES)

        assert current.remaining() == FIVE_MINUTES

    def test_asks_the_deadline_that_began_on_every_call(
        self, current: CurrentDeadline
    ) -> None:
        deadline = CountingDeadline(TEN_MINUTES)
        current.begin(deadline)

        deadline.time_left = FIVE_MINUTES
        first = current.remaining()
        deadline.time_left = ONE_SECOND
        second = current.remaining()

        assert (first, second) == (FIVE_MINUTES, ONE_SECOND)
        assert deadline.consultations == 2

    def test_does_not_ask_the_deadline_that_began_until_it_is_asked(
        self, current: CurrentDeadline
    ) -> None:
        deadline = CountingDeadline(TEN_MINUTES)

        current.begin(deadline)

        assert deadline.consultations == 0

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            pytest.param(TEN_MINUTES, FIVE_MINUTES, id="to-a-shorter-deadline"),
            pytest.param(FIVE_MINUTES, TEN_MINUTES, id="to-a-longer-deadline"),
            pytest.param(TEN_MINUTES, NO_TIME, id="to-an-expired-deadline"),
            pytest.param(NO_TIME, TEN_MINUTES, id="from-an-expired-deadline"),
        ],
    )
    def test_switches_to_the_deadline_of_the_latest_invocation(
        self,
        current: CurrentDeadline,
        clock: ManualClock,
        first: timedelta,
        second: timedelta,
    ) -> None:
        current.begin(deadline_in(clock, first))

        current.begin(deadline_in(clock, second))

        assert current.remaining() == second

    def test_stops_consulting_the_deadline_it_switched_away_from(
        self, current: CurrentDeadline
    ) -> None:
        earlier = CountingDeadline(TEN_MINUTES)
        later = CountingDeadline(FIVE_MINUTES)
        current.begin(earlier)
        current.begin(later)

        current.remaining()

        assert (earlier.consultations, later.consultations) == (0, 1)

    def test_returns_to_unlimited_time_when_cleared(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(deadline_in(clock, NO_TIME))

        current.clear()

        assert current.remaining() == UNLIMITED

    def test_stays_unlimited_when_cleared_before_any_invocation_begins(
        self, current: CurrentDeadline
    ) -> None:
        current.clear()

        assert current.remaining() == UNLIMITED

    def test_follows_a_deadline_that_begins_after_being_cleared(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(deadline_in(clock, TEN_MINUTES))
        current.clear()

        current.begin(deadline_in(clock, FIVE_MINUTES))

        assert current.remaining() == FIVE_MINUTES

    def test_keeps_each_instance_independent_of_the_others(
        self, clock: ManualClock
    ) -> None:
        first, second = CurrentDeadline(), CurrentDeadline()

        first.begin(deadline_in(clock, NO_TIME))

        assert second.remaining() == UNLIMITED

    def test_returns_to_unlimited_time_when_it_begins_with_no_deadline(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(deadline_in(clock, NO_TIME))

        current.begin(NO_DEADLINE)

        assert current.remaining() == UNLIMITED

    def test_propagates_a_failure_of_the_deadline_that_began(
        self, current: CurrentDeadline
    ) -> None:
        current.begin(FailingDeadline())

        with pytest.raises(ClockFailure):
            current.remaining()

    def test_follows_a_deadline_that_begins_after_one_that_failed(
        self, current: CurrentDeadline, clock: ManualClock
    ) -> None:
        current.begin(FailingDeadline())
        with pytest.raises(ClockFailure):
            current.remaining()

        current.begin(deadline_in(clock, FIVE_MINUTES))

        assert current.remaining() == FIVE_MINUTES


class TestCurrentDeadlineOverALambdaContext:
    @pytest.fixture
    def current(self) -> CurrentDeadline:
        return CurrentDeadline()

    @pytest.mark.parametrize("milliseconds", NO_TIME_LEFT_MILLISECONDS)
    def test_reports_no_time_for_a_context_with_no_time_left(
        self, current: CurrentDeadline, milliseconds: int
    ) -> None:
        current.begin(LambdaContextDeadline(FakeLambdaContext(milliseconds)))

        assert current.remaining() == NO_TIME

    def test_reads_the_context_again_on_every_call(
        self, current: CurrentDeadline
    ) -> None:
        context = CountingLambdaContext(GENEROUS_MILLISECONDS)
        current.begin(LambdaContextDeadline(context))

        first = current.remaining()
        context.remaining_milliseconds = SHORT_MILLISECONDS
        second = current.remaining()

        assert first == timedelta(milliseconds=GENEROUS_MILLISECONDS)
        assert second == timedelta(milliseconds=SHORT_MILLISECONDS)
        assert context.consultations == 2

    def test_stops_reading_the_context_it_switched_away_from(
        self, current: CurrentDeadline
    ) -> None:
        earlier = CountingLambdaContext(GENEROUS_MILLISECONDS)
        later = CountingLambdaContext(SHORT_MILLISECONDS)
        current.begin(LambdaContextDeadline(earlier))
        current.begin(LambdaContextDeadline(later))

        earlier.remaining_milliseconds = 0
        remaining = current.remaining()

        assert remaining == timedelta(milliseconds=SHORT_MILLISECONDS)
        assert (earlier.consultations, later.consultations) == (0, 1)
