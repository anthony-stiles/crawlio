from collections.abc import MutableMapping
from datetime import timedelta
from types import MappingProxyType

import pytest
from crawlio.adapters.memory.message_visibility import InMemoryMessageVisibility
from crawlio.ports.message_visibility import (
    MessageHandle,
    MessageVisibility,
    MessageVisibilityError,
)

from ...contracts.message_visibility_contract import MessageVisibilityContract

IN_FLIGHT_HANDLES = [MessageHandle(f"receipt-{number}", 1) for number in range(12)]
FIRST, SECOND, THIRD = IN_FLIGHT_HANDLES[:3]
STALE_HANDLE = MessageHandle("receipt-stale", 1)
OTHER_STALE_HANDLE = MessageHandle("receipt-other-stale", 2)
ONE_SECOND = timedelta(seconds=1)
NO_DELAY = timedelta(0)
FIVE_MINUTES = timedelta(minutes=5)
TEN_MINUTES = timedelta(minutes=10)
TWELVE_HOURS = timedelta(hours=12)
DELAYS_AND_THEIR_BOUNDS = [
    pytest.param(NO_DELAY, NO_DELAY, id="zero"),
    pytest.param(FIVE_MINUTES, FIVE_MINUTES, id="within-the-maximum"),
    pytest.param(TWELVE_HOURS - ONE_SECOND, TWELVE_HOURS - ONE_SECOND, id="just-below"),
    pytest.param(TWELVE_HOURS, TWELVE_HOURS, id="exactly-the-maximum"),
    pytest.param(TWELVE_HOURS + ONE_SECOND, TWELVE_HOURS, id="just-beyond"),
    pytest.param(timedelta(days=3), TWELVE_HOURS, id="several-days"),
]


class TestInMemoryMessageVisibility(MessageVisibilityContract):
    @pytest.fixture
    def visibility(self) -> MessageVisibility:
        visibility = InMemoryMessageVisibility()
        visibility.refuse(STALE_HANDLE)

        return visibility

    @pytest.fixture
    def in_flight_handles(self) -> list[MessageHandle]:
        return list(IN_FLIGHT_HANDLES)

    @pytest.fixture
    def stale_handle(self) -> MessageHandle:
        return STALE_HANDLE


class TestInMemoryMessageVisibilityPostponements:
    def setup_method(self) -> None:
        self.visibility = InMemoryMessageVisibility()

    def test_records_nothing_before_anything_is_postponed(self) -> None:
        assert dict(self.visibility.postponements) == {}

    def test_records_the_delay_of_every_postponed_handle(self) -> None:
        self.visibility.postpone({FIRST: FIVE_MINUTES, SECOND: TEN_MINUTES})

        assert dict(self.visibility.postponements) == {
            FIRST: FIVE_MINUTES,
            SECOND: TEN_MINUTES,
        }

    @pytest.mark.parametrize(("delay", "recorded"), DELAYS_AND_THEIR_BOUNDS)
    def test_records_the_delay_bounded_by_the_maximum_postponement(
        self, delay: timedelta, recorded: timedelta
    ) -> None:
        self.visibility.postpone({FIRST: delay})

        assert self.visibility.postponements[FIRST] == recorded

    def test_the_latest_delay_of_a_handle_wins(self) -> None:
        self.visibility.postpone({FIRST: TEN_MINUTES})
        self.visibility.postpone({FIRST: FIVE_MINUTES})

        assert dict(self.visibility.postponements) == {FIRST: FIVE_MINUTES}

    def test_postponing_other_handles_keeps_earlier_postponements(self) -> None:
        self.visibility.postpone({FIRST: FIVE_MINUTES})
        self.visibility.postpone({SECOND: TEN_MINUTES})

        assert dict(self.visibility.postponements) == {
            FIRST: FIVE_MINUTES,
            SECOND: TEN_MINUTES,
        }

    def test_postponing_nothing_records_nothing(self) -> None:
        self.visibility.postpone({})

        assert dict(self.visibility.postponements) == {}

    def test_does_not_keep_the_mapping_it_was_given(self) -> None:
        delays = {FIRST: FIVE_MINUTES}

        self.visibility.postpone(delays)
        delays[SECOND] = TEN_MINUTES
        delays[FIRST] = TEN_MINUTES

        assert dict(self.visibility.postponements) == {FIRST: FIVE_MINUTES}

    def test_accepts_a_read_only_mapping_of_delays(self) -> None:
        delays = MappingProxyType({FIRST: FIVE_MINUTES})

        unpostponed = self.visibility.postpone(delays)

        assert unpostponed == frozenset()
        assert dict(self.visibility.postponements) == {FIRST: FIVE_MINUTES}

    def test_postponements_read_earlier_do_not_change_after_later_calls(self) -> None:
        self.visibility.postpone({FIRST: FIVE_MINUTES})
        earlier = self.visibility.postponements

        self.visibility.postpone({FIRST: TEN_MINUTES, SECOND: TEN_MINUTES})

        assert dict(earlier) == {FIRST: FIVE_MINUTES}

    def test_exposes_postponements_that_cannot_be_modified(self) -> None:
        self.visibility.postpone({FIRST: FIVE_MINUTES})

        assert not isinstance(self.visibility.postponements, MutableMapping)


class TestInMemoryMessageVisibilityRefusals:
    def setup_method(self) -> None:
        self.visibility = InMemoryMessageVisibility()

    def test_returns_a_refused_handle_and_does_not_record_it(self) -> None:
        self.visibility.refuse(STALE_HANDLE)

        unpostponed = self.visibility.postpone({STALE_HANDLE: FIVE_MINUTES})

        assert unpostponed == frozenset({STALE_HANDLE})
        assert dict(self.visibility.postponements) == {}

    def test_records_the_postponed_handles_beside_a_refused_one(self) -> None:
        self.visibility.refuse(STALE_HANDLE)

        self.visibility.postpone({FIRST: FIVE_MINUTES, STALE_HANDLE: TEN_MINUTES})

        assert dict(self.visibility.postponements) == {FIRST: FIVE_MINUTES}

    def test_refuses_every_handle_it_was_told_to_refuse(self) -> None:
        self.visibility.refuse(STALE_HANDLE, OTHER_STALE_HANDLE)

        unpostponed = self.visibility.postpone(
            {
                FIRST: FIVE_MINUTES,
                STALE_HANDLE: FIVE_MINUTES,
                OTHER_STALE_HANDLE: NO_DELAY,
            }
        )

        assert unpostponed == frozenset({STALE_HANDLE, OTHER_STALE_HANDLE})

    def test_refuses_a_handle_equal_to_the_one_it_was_told_to_refuse(self) -> None:
        self.visibility.refuse(MessageHandle("receipt-stale", 1))

        unpostponed = self.visibility.postpone(
            {MessageHandle("receipt-stale", 1): NO_DELAY}
        )

        assert unpostponed == frozenset({STALE_HANDLE})

    def test_does_not_refuse_a_handle_that_differs_only_by_receive_count(self) -> None:
        self.visibility.refuse(MessageHandle("receipt-stale", 1))

        unpostponed = self.visibility.postpone(
            {MessageHandle("receipt-stale", 2): NO_DELAY}
        )

        assert unpostponed == frozenset()

    def test_refusing_a_postponed_handle_keeps_its_delay_and_returns_it_afterwards(
        self,
    ) -> None:
        self.visibility.postpone({FIRST: FIVE_MINUTES})
        self.visibility.refuse(FIRST)

        unpostponed = self.visibility.postpone({FIRST: TEN_MINUTES})

        assert unpostponed == frozenset({FIRST})
        assert dict(self.visibility.postponements) == {FIRST: FIVE_MINUTES}

    def test_only_returns_refused_handles_that_were_requested(self) -> None:
        self.visibility.refuse(STALE_HANDLE, OTHER_STALE_HANDLE)

        unpostponed = self.visibility.postpone({FIRST: FIVE_MINUTES})

        assert unpostponed == frozenset()


class TestInMemoryMessageVisibilityRejections:
    def setup_method(self) -> None:
        self.visibility = InMemoryMessageVisibility()

    def test_records_nothing_when_one_delay_among_valid_ones_is_negative(self) -> None:
        delays = {FIRST: FIVE_MINUTES, SECOND: -ONE_SECOND, THIRD: TEN_MINUTES}

        with pytest.raises(MessageVisibilityError):
            self.visibility.postpone(delays)

        assert dict(self.visibility.postponements) == {}

    def test_records_nothing_when_the_negative_delay_comes_first(self) -> None:
        delays = {FIRST: -ONE_SECOND, SECOND: FIVE_MINUTES}

        with pytest.raises(MessageVisibilityError):
            self.visibility.postpone(delays)

        assert dict(self.visibility.postponements) == {}

    def test_keeps_earlier_postponements_when_a_later_call_is_rejected(self) -> None:
        self.visibility.postpone({FIRST: FIVE_MINUTES})

        with pytest.raises(MessageVisibilityError):
            self.visibility.postpone({FIRST: TEN_MINUTES, SECOND: -ONE_SECOND})

        assert dict(self.visibility.postponements) == {FIRST: FIVE_MINUTES}

    def test_rejects_a_negative_delay_for_a_refused_handle(self) -> None:
        self.visibility.refuse(STALE_HANDLE)

        with pytest.raises(MessageVisibilityError):
            self.visibility.postpone({STALE_HANDLE: -ONE_SECOND, FIRST: FIVE_MINUTES})

        assert dict(self.visibility.postponements) == {}
