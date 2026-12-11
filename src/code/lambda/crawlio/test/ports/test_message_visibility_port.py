from datetime import timedelta

import pytest
from crawlio.ports.message_visibility import (
    MAXIMUM_POSTPONEMENT,
    MessageHandle,
    MessageVisibilityError,
    bounded_postponement,
)
from hypothesis import given
from hypothesis import strategies as st

RECEIPT_HANDLE = "receipt-1"
ONE_SECOND = timedelta(seconds=1)
NO_DELAY = timedelta(0)
TWELVE_HOURS = timedelta(hours=12)
DELAYS_WITHIN_THE_MAXIMUM = [
    pytest.param(NO_DELAY, id="zero"),
    pytest.param(ONE_SECOND, id="one-second"),
    pytest.param(timedelta(minutes=5), id="five-minutes"),
    pytest.param(TWELVE_HOURS - ONE_SECOND, id="just-below-the-maximum"),
    pytest.param(TWELVE_HOURS, id="exactly-the-maximum"),
]
DELAYS_BEYOND_THE_MAXIMUM = [
    pytest.param(TWELVE_HOURS + ONE_SECOND, id="just-beyond-the-maximum"),
    pytest.param(timedelta(days=1), id="one-day"),
    pytest.param(timedelta(days=7), id="one-week"),
]
NEGATIVE_DELAYS = [
    pytest.param(-ONE_SECOND, id="one-second-early"),
    pytest.param(-timedelta(days=1), id="one-day-early"),
    pytest.param(-timedelta(microseconds=1), id="one-microsecond-early"),
]
BLANK_RECEIPT_HANDLES = [
    pytest.param("", id="empty"),
    pytest.param(" ", id="space"),
    pytest.param("   ", id="spaces"),
    pytest.param("\t\n", id="tab-and-newline"),
]
INVALID_RECEIVE_COUNTS = [
    pytest.param(0, id="zero"),
    pytest.param(-1, id="negative-one"),
    pytest.param(-3, id="negative-three"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
]
VALID_RECEIVE_COUNTS = [
    pytest.param(1, id="first-delivery"),
    pytest.param(2, id="second-delivery"),
    pytest.param(1000, id="many-deliveries"),
]


class TestMessageHandle:
    def test_keeps_the_receipt_handle_and_receive_count(self) -> None:
        handle = MessageHandle(RECEIPT_HANDLE, 2)

        assert handle.receipt_handle == RECEIPT_HANDLE
        assert handle.receive_count == 2

    @pytest.mark.parametrize("receive_count", VALID_RECEIVE_COUNTS)
    def test_accepts_a_positive_receive_count(self, receive_count: int) -> None:
        handle = MessageHandle(RECEIPT_HANDLE, receive_count)

        assert handle.receive_count == receive_count

    @pytest.mark.parametrize("receive_count", INVALID_RECEIVE_COUNTS)
    def test_rejects_a_receive_count_that_is_not_a_positive_integer(
        self, receive_count: int
    ) -> None:
        with pytest.raises(MessageVisibilityError):
            MessageHandle(RECEIPT_HANDLE, receive_count)

    @pytest.mark.parametrize("receive_count", INVALID_RECEIVE_COUNTS)
    def test_names_the_rejected_receive_count(self, receive_count: int) -> None:
        with pytest.raises(MessageVisibilityError) as rejection:
            MessageHandle(RECEIPT_HANDLE, receive_count)

        assert str(receive_count) in str(rejection.value)

    @pytest.mark.parametrize("receipt_handle", BLANK_RECEIPT_HANDLES)
    def test_rejects_a_blank_receipt_handle(self, receipt_handle: str) -> None:
        with pytest.raises(MessageVisibilityError):
            MessageHandle(receipt_handle, 1)

    def test_names_the_rejected_receipt_handle(self) -> None:
        blank = "   "

        with pytest.raises(MessageVisibilityError) as rejection:
            MessageHandle(blank, 1)

        assert blank in str(rejection.value)

    def test_handles_with_the_same_values_are_equal(self) -> None:
        assert MessageHandle(RECEIPT_HANDLE, 1) == MessageHandle(RECEIPT_HANDLE, 1)

    def test_handles_with_different_receive_counts_are_different(self) -> None:
        assert MessageHandle(RECEIPT_HANDLE, 1) != MessageHandle(RECEIPT_HANDLE, 2)

    def test_handles_with_different_receipt_handles_are_different(self) -> None:
        assert MessageHandle("receipt-1", 1) != MessageHandle("receipt-2", 1)

    def test_equal_handles_hash_alike(self) -> None:
        assert hash(MessageHandle(RECEIPT_HANDLE, 1)) == hash(
            MessageHandle(RECEIPT_HANDLE, 1)
        )

    def test_finds_a_delay_by_an_equal_handle_when_used_as_a_dictionary_key(
        self,
    ) -> None:
        delays = {MessageHandle(RECEIPT_HANDLE, 1): ONE_SECOND}

        assert delays[MessageHandle(RECEIPT_HANDLE, 1)] == ONE_SECOND

    def test_keeps_one_entry_for_equal_handles_used_as_dictionary_keys(self) -> None:
        delays = {
            MessageHandle(RECEIPT_HANDLE, 1): ONE_SECOND,
            MessageHandle(RECEIPT_HANDLE, 1): TWELVE_HOURS,
        }

        assert delays == {MessageHandle(RECEIPT_HANDLE, 1): TWELVE_HOURS}

    def test_keeps_separate_entries_for_handles_that_differ_only_by_receive_count(
        self,
    ) -> None:
        delays = {
            MessageHandle(RECEIPT_HANDLE, 1): ONE_SECOND,
            MessageHandle(RECEIPT_HANDLE, 2): TWELVE_HOURS,
        }

        assert len(delays) == 2


class TestBoundedPostponement:
    def test_maximum_postponement_is_twelve_hours(self) -> None:
        assert MAXIMUM_POSTPONEMENT == TWELVE_HOURS

    @pytest.mark.parametrize("delay", DELAYS_WITHIN_THE_MAXIMUM)
    def test_keeps_a_delay_within_the_maximum(self, delay: timedelta) -> None:
        assert bounded_postponement(delay) == delay

    @pytest.mark.parametrize("delay", DELAYS_BEYOND_THE_MAXIMUM)
    def test_clamps_a_delay_beyond_the_maximum(self, delay: timedelta) -> None:
        assert bounded_postponement(delay) == TWELVE_HOURS

    @pytest.mark.parametrize("delay", NEGATIVE_DELAYS)
    def test_rejects_a_negative_delay(self, delay: timedelta) -> None:
        with pytest.raises(MessageVisibilityError):
            bounded_postponement(delay)

    @given(st.timedeltas(min_value=NO_DELAY, max_value=TWELVE_HOURS))
    def test_keeps_every_delay_up_to_the_maximum(self, delay: timedelta) -> None:
        assert bounded_postponement(delay) == delay

    @given(
        st.timedeltas(
            min_value=TWELVE_HOURS + timedelta(microseconds=1),
            max_value=timedelta(days=365),
        )
    )
    def test_clamps_every_delay_beyond_the_maximum(self, delay: timedelta) -> None:
        assert bounded_postponement(delay) == TWELVE_HOURS

    @given(st.timedeltas(max_value=-timedelta(microseconds=1)))
    def test_rejects_every_negative_delay(self, delay: timedelta) -> None:
        with pytest.raises(MessageVisibilityError):
            bounded_postponement(delay)
