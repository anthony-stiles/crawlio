from datetime import timedelta

import pytest
from crawlio.adapters.aws.lambda_deadline import (
    LambdaContextDeadline,
    RemainingTimeSource,
)
from crawlio.ports.deadline import InvocationDeadline

from ...contracts.invocation_deadline_contract import InvocationDeadlineContract

NO_TIME = timedelta(0)
FIVE_MINUTES_IN_MILLIS = 300_000
EXACT_MILLIS = [
    pytest.param(1, id="one-millisecond"),
    pytest.param(999, id="just-under-a-second"),
    pytest.param(1_000, id="one-second"),
    pytest.param(1_500, id="one-and-a-half-seconds"),
    pytest.param(25_001, id="just-over-the-invocation-reserve"),
    pytest.param(899_999, id="just-under-fifteen-minutes"),
]
NEGATIVE_MILLIS = [
    pytest.param(-1, id="one-millisecond-past"),
    pytest.param(-5_000, id="five-seconds-past"),
]


class FakeLambdaContext:
    def __init__(self, remaining_millis: int) -> None:
        self.remaining_millis = remaining_millis
        self.reads = 0

    def get_remaining_time_in_millis(self) -> int:
        self.reads += 1

        return self.remaining_millis


class TestLambdaContextDeadlineContract(InvocationDeadlineContract):
    @pytest.fixture
    def deadline_with_time_left(self) -> InvocationDeadline:
        return LambdaContextDeadline(FakeLambdaContext(FIVE_MINUTES_IN_MILLIS))

    @pytest.fixture
    def expired_deadline(self) -> InvocationDeadline:
        return LambdaContextDeadline(FakeLambdaContext(0))


class TestLambdaContextDeadline:
    @pytest.mark.parametrize("remaining_millis", EXACT_MILLIS)
    def test_converts_milliseconds_exactly(self, remaining_millis: int) -> None:
        deadline = LambdaContextDeadline(FakeLambdaContext(remaining_millis))

        assert deadline.remaining() == timedelta(milliseconds=remaining_millis)

    @pytest.mark.parametrize("remaining_millis", NEGATIVE_MILLIS)
    def test_reports_no_time_when_the_context_reports_negative_millis(
        self, remaining_millis: int
    ) -> None:
        deadline = LambdaContextDeadline(FakeLambdaContext(remaining_millis))

        assert deadline.remaining() == NO_TIME

    def test_reads_the_context_on_every_call(self) -> None:
        context = FakeLambdaContext(FIVE_MINUTES_IN_MILLIS)
        deadline = LambdaContextDeadline(context)

        context.remaining_millis = 90_000
        first = deadline.remaining()
        context.remaining_millis = 2_500
        second = deadline.remaining()

        assert first == timedelta(seconds=90)
        assert second == timedelta(milliseconds=2_500)
        assert context.reads == 2

    def test_does_not_read_the_context_until_asked(self) -> None:
        context = FakeLambdaContext(FIVE_MINUTES_IN_MILLIS)

        LambdaContextDeadline(context)

        assert context.reads == 0

    def test_accepts_any_object_that_reports_remaining_milliseconds(self) -> None:
        context: RemainingTimeSource = FakeLambdaContext(FIVE_MINUTES_IN_MILLIS)

        deadline = LambdaContextDeadline(context)

        assert deadline.remaining() == timedelta(milliseconds=FIVE_MINUTES_IN_MILLIS)
