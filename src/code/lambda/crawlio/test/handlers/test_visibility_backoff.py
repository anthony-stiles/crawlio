import math
import random
import re
import tracemalloc
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from enum import IntEnum
from typing import cast

import pytest
from crawlio.handlers.visibility_backoff import (
    FIRST_RETRY_CAP,
    LONGEST_RETRY_CAP,
    RetryBackoff,
    RetryBackoffError,
    UniformSource,
)
from hypothesis import given
from hypothesis import strategies as st

CAP_SECONDS_BY_RECEIVE_COUNT = {
    1: 60,
    2: 120,
    3: 240,
    4: 480,
    5: 960,
    6: 1920,
    7: 3600,
    8: 3600,
}
RECEIVE_COUNTS_WITH_CAPS = [
    pytest.param(
        receive_count, timedelta(seconds=seconds), id=f"receive-{receive_count}"
    )
    for receive_count, seconds in CAP_SECONDS_BY_RECEIVE_COUNT.items()
]
HUGE_RECEIVE_COUNTS = [
    pytest.param(10**9, id="a-billion"),
    pytest.param(2**62, id="half-of-signed-64-bit"),
    pytest.param(2**63 - 1, id="largest-signed-64-bit"),
    pytest.param(2**63, id="beyond-signed-64-bit"),
    pytest.param(2**64, id="beyond-unsigned-64-bit"),
    pytest.param(10**100, id="googol"),
]
INVALID_RECEIVE_COUNTS = [
    pytest.param(0, id="zero"),
    pytest.param(-1, id="negative"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
]
SOURCE_ANSWERS_BELOW_THE_RANGE = [
    pytest.param(-1.0, id="slightly-negative"),
    pytest.param(-1e9, id="very-negative"),
    pytest.param(-math.inf, id="negative-infinity"),
]
SHARES_ABOVE_THE_RANGE = [
    pytest.param(1.5, id="half-again-too-large"),
    pytest.param(1e12, id="far-too-large"),
    pytest.param(math.inf, id="infinity"),
]
RECEIVE_COUNTS_THAT_ARE_NOT_INTEGERS = [
    pytest.param(1.0, id="integral-float"),
    pytest.param(1.5, id="fractional-float"),
    pytest.param(math.nan, id="nan"),
    pytest.param(math.inf, id="infinity"),
    pytest.param("1", id="text"),
    pytest.param(None, id="none"),
    pytest.param(Decimal(1), id="decimal"),
]
SEED = 20261209
MAXIMUM_BYTES_FOR_A_HUGE_RECEIVE_COUNT = 100_000
DEFAULT_SOURCE_SAMPLE_SIZE = 20
ONE_MICROSECOND = timedelta(microseconds=1)
ONE_MICROSECOND_IN_SECONDS = ONE_MICROSECOND.total_seconds()
MICROSECONDS_PER_SECOND = 1_000_000


class QueueAttempt(IntEnum):
    NEVER = 0
    FIRST = 1
    SIXTH = 6
    SEVENTH = 7


class ReceiveCountFromQueue(int):
    pass


class SecondsFromSource(float):
    pass


class RecordingUniformSource:
    def __init__(self, answer: Callable[[float, float], float]) -> None:
        self.answer = answer
        self.calls: list[tuple[float, float]] = []

    def uniform(self, a: float, b: float) -> float:
        self.calls.append((a, b))
        return self.answer(a, b)


class FalsyUniformSource(RecordingUniformSource):
    def __bool__(self) -> bool:
        return False


NOT_A_NUMBER_ANSWERS = [
    pytest.param(math.nan, id="nan"),
    pytest.param(-math.nan, id="negative-nan"),
    pytest.param(SecondsFromSource(math.nan), id="float-subclass-nan"),
]
INT_SUBCLASS_RECEIVE_COUNTS_WITH_CAPS = [
    pytest.param(QueueAttempt.FIRST, FIRST_RETRY_CAP, id="enum-first"),
    pytest.param(QueueAttempt.SIXTH, timedelta(seconds=1920), id="enum-sixth"),
    pytest.param(QueueAttempt.SEVENTH, LONGEST_RETRY_CAP, id="enum-seventh"),
    pytest.param(ReceiveCountFromQueue(2), timedelta(seconds=120), id="plain-second"),
    pytest.param(ReceiveCountFromQueue(2**62), LONGEST_RETRY_CAP, id="plain-huge"),
]
INT_SUBCLASS_RECEIVE_COUNTS_BELOW_ONE = [
    pytest.param(QueueAttempt.NEVER, id="enum-zero"),
    pytest.param(ReceiveCountFromQueue(0), id="plain-zero"),
    pytest.param(ReceiveCountFromQueue(-3), id="plain-negative"),
]


def always(value: float) -> Callable[[float, float], float]:
    return lambda _low, _high: value


def share_of_range(share: float) -> Callable[[float, float], float]:
    return lambda low, high: low + share * (high - low)


def recording_source_answering(share: float) -> RecordingUniformSource:
    return RecordingUniformSource(share_of_range(share))


def delays_across_receive_counts(backoff: RetryBackoff) -> list[timedelta]:
    return [backoff.delay_for(receive_count) for receive_count in range(1, 9)]


def caps_across_receive_counts(backoff: RetryBackoff) -> list[timedelta]:
    return [backoff.cap_for(receive_count) for receive_count in range(1, 9)]


def as_receive_count(value: object) -> int:
    return cast(int, value)


def peak_bytes_allocated_by(action: Callable[[], object]) -> int:
    tracemalloc.start()
    try:
        action()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


class TestRetryCap:
    def setup_method(self) -> None:
        self.backoff = RetryBackoff(recording_source_answering(0.0))

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_doubles_from_a_minute_up_to_an_hour(
        self, receive_count: int, cap: timedelta
    ) -> None:
        assert self.backoff.cap_for(receive_count) == cap

    def test_first_receive_is_capped_at_the_first_retry_cap(self) -> None:
        assert self.backoff.cap_for(1) == FIRST_RETRY_CAP

    def test_stops_growing_at_the_longest_retry_cap(self) -> None:
        assert self.backoff.cap_for(6) < LONGEST_RETRY_CAP
        assert self.backoff.cap_for(7) == LONGEST_RETRY_CAP
        assert self.backoff.cap_for(8) == LONGEST_RETRY_CAP

    @pytest.mark.parametrize("receive_count", HUGE_RECEIVE_COUNTS)
    def test_answers_the_longest_retry_cap_for_a_huge_receive_count(
        self, receive_count: int
    ) -> None:
        assert self.backoff.cap_for(receive_count) == LONGEST_RETRY_CAP

    def test_does_not_compute_a_power_for_a_huge_receive_count(self) -> None:
        peak_bytes = peak_bytes_allocated_by(lambda: self.backoff.cap_for(10**9))

        assert peak_bytes < MAXIMUM_BYTES_FOR_A_HUGE_RECEIVE_COUNT

    @pytest.mark.parametrize("receive_count", INVALID_RECEIVE_COUNTS)
    def test_rejects_a_receive_count_that_is_not_a_positive_integer(
        self, receive_count: int
    ) -> None:
        with pytest.raises(RetryBackoffError, match=re.escape(str(receive_count))):
            self.backoff.cap_for(receive_count)


class TestEqualJitterDelay:
    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_asks_once_for_a_random_share_of_the_upper_half_of_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        source = recording_source_answering(0.5)

        RetryBackoff(source).delay_for(receive_count)

        assert source.calls == [(0.0, cap.total_seconds() / 2)]

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_never_retries_sooner_than_half_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(0.0))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_never_retries_later_than_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(1.0))

        delay = backoff.delay_for(receive_count)

        assert delay == cap

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_adds_the_random_share_to_half_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(0.25))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2 + cap / 8

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    @pytest.mark.parametrize("answer", SOURCE_ANSWERS_BELOW_THE_RANGE)
    def test_clamps_a_source_value_below_zero_to_half_the_cap(
        self, receive_count: int, cap: timedelta, answer: float
    ) -> None:
        backoff = RetryBackoff(RecordingUniformSource(always(answer)))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    @pytest.mark.parametrize("share", SHARES_ABOVE_THE_RANGE)
    def test_clamps_a_source_value_above_half_the_cap_to_the_cap(
        self, receive_count: int, cap: timedelta, share: float
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(share))

        delay = backoff.delay_for(receive_count)

        assert delay == cap

    @pytest.mark.parametrize("receive_count", HUGE_RECEIVE_COUNTS)
    def test_spreads_a_huge_receive_count_across_the_longest_retry_cap(
        self, receive_count: int
    ) -> None:
        source = recording_source_answering(0.5)

        delay = RetryBackoff(source).delay_for(receive_count)

        assert source.calls == [(0.0, LONGEST_RETRY_CAP.total_seconds() / 2)]
        assert delay == LONGEST_RETRY_CAP / 2 + LONGEST_RETRY_CAP / 4

    @pytest.mark.parametrize("receive_count", INVALID_RECEIVE_COUNTS)
    def test_rejects_a_receive_count_that_is_not_a_positive_integer(
        self, receive_count: int
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(0.5))

        with pytest.raises(RetryBackoffError, match=re.escape(str(receive_count))):
            backoff.delay_for(receive_count)

    @pytest.mark.parametrize("receive_count", INVALID_RECEIVE_COUNTS)
    def test_does_not_draw_randomness_for_a_rejected_receive_count(
        self, receive_count: int
    ) -> None:
        source = recording_source_answering(0.5)

        with pytest.raises(RetryBackoffError):
            RetryBackoff(source).delay_for(receive_count)

        assert source.calls == []


class TestRandomnessSources:
    def test_a_seeded_random_generator_is_a_uniform_source(self) -> None:
        source: UniformSource = random.Random(SEED)

        delay = RetryBackoff(source).delay_for(3)

        expected_share = random.Random(SEED).uniform(0.0, 120.0)
        assert delay == timedelta(seconds=120) + timedelta(seconds=expected_share)

    def test_the_source_can_be_given_by_keyword(self) -> None:
        source = recording_source_answering(1.0)

        delay = RetryBackoff(randomness=source).delay_for(2)

        assert delay == timedelta(seconds=120)

    def test_the_same_seed_gives_the_same_delays(self) -> None:
        first = RetryBackoff(random.Random(SEED))
        second = RetryBackoff(random.Random(SEED))

        first_delays = delays_across_receive_counts(first)
        second_delays = delays_across_receive_counts(second)

        assert first_delays == second_delays

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_the_default_source_stays_within_half_the_cap_and_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff()

        delays = [backoff.delay_for(receive_count) for _ in range(50)]

        assert all(cap / 2 <= delay <= cap for delay in delays)

    def test_the_default_source_varies_the_delay(self) -> None:
        backoff = RetryBackoff()

        delays = {backoff.delay_for(7) for _ in range(DEFAULT_SOURCE_SAMPLE_SIZE)}

        assert len(delays) > 1


class TestDelayProperties:
    @given(
        receive_count=st.integers(min_value=1, max_value=10**6),
        share=st.floats(min_value=0.0, max_value=1.0),
    )
    def test_delay_lands_between_half_the_cap_and_the_cap(
        self, receive_count: int, share: float
    ) -> None:
        source = recording_source_answering(share)
        backoff = RetryBackoff(source)

        delay = backoff.delay_for(receive_count)

        cap = backoff.cap_for(receive_count)
        random_share = timedelta(seconds=share * cap.total_seconds() / 2)
        assert cap / 2 <= delay <= cap
        assert source.calls == [(0.0, cap.total_seconds() / 2)]
        assert abs(delay - (cap / 2 + random_share)) <= ONE_MICROSECOND


class TestCapDrawsNoRandomness:
    def test_asks_the_source_for_nothing(self) -> None:
        source = recording_source_answering(0.5)
        backoff = RetryBackoff(source)

        caps_across_receive_counts(backoff)
        backoff.cap_for(10**9)

        assert source.calls == []

    def test_leaves_a_seeded_generator_where_it_was(self) -> None:
        generator = random.Random(SEED)
        untouched_state = random.Random(SEED).getstate()

        caps_across_receive_counts(RetryBackoff(generator))

        assert generator.getstate() == untouched_state

    def test_does_not_ask_the_source_for_a_rejected_receive_count(self) -> None:
        source = recording_source_answering(0.5)

        with pytest.raises(RetryBackoffError):
            RetryBackoff(source).cap_for(0)

        assert source.calls == []

    def test_is_unaffected_by_the_delays_drawn_before_it(self) -> None:
        backoff = RetryBackoff(random.Random(SEED))
        caps_before = caps_across_receive_counts(backoff)

        delays_across_receive_counts(backoff)

        assert caps_across_receive_counts(backoff) == caps_before


class TestRetryCapProperties:
    @given(receive_count=st.integers(min_value=1, max_value=2**70))
    def test_never_shrinks_as_the_receive_count_grows(self, receive_count: int) -> None:
        backoff = RetryBackoff(recording_source_answering(0.0))

        assert backoff.cap_for(receive_count) <= backoff.cap_for(receive_count + 1)

    @given(receive_count=st.integers(min_value=1, max_value=2**70))
    def test_stays_between_the_first_and_the_longest_retry_cap(
        self, receive_count: int
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(0.0))

        cap = backoff.cap_for(receive_count)

        assert FIRST_RETRY_CAP <= cap <= LONGEST_RETRY_CAP


class TestReceiveCountsThatAreNotIntegers:
    @pytest.mark.parametrize("value", RECEIVE_COUNTS_THAT_ARE_NOT_INTEGERS)
    def test_cap_rejects_the_value_instead_of_failing_on_its_type(
        self, value: object
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(0.5))

        with pytest.raises(RetryBackoffError, match=re.escape(str(value))):
            backoff.cap_for(as_receive_count(value))

    @pytest.mark.parametrize("value", RECEIVE_COUNTS_THAT_ARE_NOT_INTEGERS)
    def test_delay_rejects_the_value_without_drawing_randomness(
        self, value: object
    ) -> None:
        source = recording_source_answering(0.5)

        with pytest.raises(RetryBackoffError, match=re.escape(str(value))):
            RetryBackoff(source).delay_for(as_receive_count(value))

        assert source.calls == []


class TestIntegerSubclassReceiveCounts:
    @pytest.mark.parametrize(
        ("receive_count", "cap"), INT_SUBCLASS_RECEIVE_COUNTS_WITH_CAPS
    )
    def test_caps_an_integer_subclass_like_the_plain_integer(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(recording_source_answering(0.0))

        assert backoff.cap_for(receive_count) == cap

    @pytest.mark.parametrize(
        ("receive_count", "cap"), INT_SUBCLASS_RECEIVE_COUNTS_WITH_CAPS
    )
    def test_delays_an_integer_subclass_like_the_plain_integer(
        self, receive_count: int, cap: timedelta
    ) -> None:
        source = recording_source_answering(1.0)

        delay = RetryBackoff(source).delay_for(receive_count)

        assert delay == cap
        assert source.calls == [(0.0, cap.total_seconds() / 2)]

    @pytest.mark.parametrize("receive_count", INT_SUBCLASS_RECEIVE_COUNTS_BELOW_ONE)
    def test_rejects_an_integer_subclass_below_one(self, receive_count: int) -> None:
        source = recording_source_answering(0.5)
        backoff = RetryBackoff(source)

        with pytest.raises(RetryBackoffError, match=re.escape(str(receive_count))):
            backoff.cap_for(receive_count)
        with pytest.raises(RetryBackoffError, match=re.escape(str(receive_count))):
            backoff.delay_for(receive_count)

        assert source.calls == []


class TestUnusualSourceAnswers:
    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    @pytest.mark.parametrize("answer", NOT_A_NUMBER_ANSWERS)
    def test_treats_an_answer_that_is_not_a_number_as_the_lower_bound(
        self, receive_count: int, cap: timedelta, answer: float
    ) -> None:
        backoff = RetryBackoff(RecordingUniformSource(always(answer)))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2

    @given(
        receive_count=st.integers(min_value=1, max_value=2**70),
        answer=st.one_of(st.floats(), st.just(math.nan)),
    )
    def test_any_float_answer_lands_between_half_the_cap_and_the_cap(
        self, receive_count: int, answer: float
    ) -> None:
        backoff = RetryBackoff(RecordingUniformSource(always(answer)))

        delay = backoff.delay_for(receive_count)

        cap = backoff.cap_for(receive_count)
        assert cap / 2 <= delay <= cap

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_accepts_an_integer_answer(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(RecordingUniformSource(always(10)))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2 + timedelta(seconds=10)

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_clamps_an_integer_answer_beyond_any_float_to_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(RecordingUniformSource(always(10**400)))

        delay = backoff.delay_for(receive_count)

        assert delay == cap

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_clamps_an_integer_answer_below_any_float_to_half_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(RecordingUniformSource(always(-(10**400))))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_accepts_a_float_subclass_answer(
        self, receive_count: int, cap: timedelta
    ) -> None:
        source = RecordingUniformSource(lambda _low, high: SecondsFromSource(high / 4))

        delay = RetryBackoff(source).delay_for(receive_count)

        assert delay == cap / 2 + cap / 8

    def test_uses_a_source_that_is_falsy(self) -> None:
        source = FalsyUniformSource(share_of_range(1.0))

        delay = RetryBackoff(source).delay_for(2)

        assert delay == timedelta(seconds=120)
        assert source.calls == [(0.0, 60.0)]


class TestMicrosecondResolution:
    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_adds_a_single_microsecond_to_half_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(
            RecordingUniformSource(always(ONE_MICROSECOND_IN_SECONDS))
        )

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2 + ONE_MICROSECOND

    @pytest.mark.parametrize(("receive_count", "cap"), RECEIVE_COUNTS_WITH_CAPS)
    def test_stops_a_single_microsecond_short_of_the_cap(
        self, receive_count: int, cap: timedelta
    ) -> None:
        backoff = RetryBackoff(
            RecordingUniformSource(lambda _low, high: high - ONE_MICROSECOND_IN_SECONDS)
        )

        delay = backoff.delay_for(receive_count)

        assert delay == cap - ONE_MICROSECOND

    @given(
        receive_count=st.sampled_from(sorted(CAP_SECONDS_BY_RECEIVE_COUNT)),
        data=st.data(),
    )
    def test_adds_any_whole_number_of_microseconds_exactly(
        self, receive_count: int, data: st.DataObject
    ) -> None:
        cap = timedelta(seconds=CAP_SECONDS_BY_RECEIVE_COUNT[receive_count])
        added = data.draw(
            st.integers(min_value=0, max_value=cap // (2 * ONE_MICROSECOND))
        )
        share = added / MICROSECONDS_PER_SECOND
        backoff = RetryBackoff(RecordingUniformSource(always(share)))

        delay = backoff.delay_for(receive_count)

        assert delay == cap / 2 + timedelta(microseconds=added)
