from datetime import timedelta

import pytest
from crawlio.ports.message_visibility import (
    MessageHandle,
    MessageVisibility,
    MessageVisibilityError,
)

FIVE_MINUTES = timedelta(minutes=5)
NO_DELAY = timedelta(0)
BEYOND_THE_MAXIMUM = timedelta(hours=13)
ONE_SECOND_EARLY = -timedelta(seconds=1)


def delays_for(
    handles: list[MessageHandle], delay: timedelta = FIVE_MINUTES
) -> dict[MessageHandle, timedelta]:
    return {handle: delay for handle in handles}


class MessageVisibilityContract:
    @pytest.fixture
    def visibility(self) -> MessageVisibility:
        raise NotImplementedError

    @pytest.fixture
    def in_flight_handles(self) -> list[MessageHandle]:
        raise NotImplementedError

    @pytest.fixture
    def stale_handle(self) -> MessageHandle:
        raise NotImplementedError

    def test_postponing_nothing_leaves_nothing_unpostponed(
        self, visibility: MessageVisibility
    ) -> None:
        assert visibility.postpone({}) == frozenset()

    def test_postponing_in_flight_messages_leaves_nothing_unpostponed(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        unpostponed = visibility.postpone(delays_for(in_flight_handles))

        assert unpostponed == frozenset()

    def test_a_stale_handle_among_in_flight_messages_is_the_only_one_unpostponed(
        self,
        visibility: MessageVisibility,
        in_flight_handles: list[MessageHandle],
        stale_handle: MessageHandle,
    ) -> None:
        unpostponed = visibility.postpone(
            delays_for([*in_flight_handles, stale_handle])
        )

        assert unpostponed == frozenset({stale_handle})

    def test_a_stale_handle_alone_is_unpostponed(
        self, visibility: MessageVisibility, stale_handle: MessageHandle
    ) -> None:
        unpostponed = visibility.postpone(delays_for([stale_handle]))

        assert unpostponed == frozenset({stale_handle})

    def test_unpostponed_handles_are_always_among_the_requested_handles(
        self,
        visibility: MessageVisibility,
        in_flight_handles: list[MessageHandle],
        stale_handle: MessageHandle,
    ) -> None:
        requested = delays_for([*in_flight_handles[:3], stale_handle])

        unpostponed = visibility.postpone(requested)

        assert unpostponed <= requested.keys()

    def test_a_zero_delay_is_accepted(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        unpostponed = visibility.postpone(delays_for(in_flight_handles, NO_DELAY))

        assert unpostponed == frozenset()

    def test_a_delay_beyond_the_maximum_is_accepted(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        unpostponed = visibility.postpone(
            delays_for(in_flight_handles, BEYOND_THE_MAXIMUM)
        )

        assert unpostponed == frozenset()

    def test_a_negative_delay_is_rejected(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        with pytest.raises(MessageVisibilityError):
            visibility.postpone(delays_for(in_flight_handles[:1], ONE_SECOND_EARLY))

    def test_a_negative_delay_among_valid_delays_is_rejected(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        delays = delays_for(in_flight_handles)
        delays[in_flight_handles[-1]] = ONE_SECOND_EARLY

        with pytest.raises(MessageVisibilityError):
            visibility.postpone(delays)

    def test_the_result_is_a_frozenset_when_nothing_is_unpostponed(
        self, visibility: MessageVisibility, in_flight_handles: list[MessageHandle]
    ) -> None:
        unpostponed = visibility.postpone(delays_for(in_flight_handles))

        assert isinstance(unpostponed, frozenset)

    def test_the_result_is_a_frozenset_when_a_handle_is_unpostponed(
        self, visibility: MessageVisibility, stale_handle: MessageHandle
    ) -> None:
        unpostponed = visibility.postpone(delays_for([stale_handle]))

        assert isinstance(unpostponed, frozenset)
