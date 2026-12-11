from datetime import timedelta

import pytest
from crawlio.ports.deadline import InvocationDeadline

NO_TIME = timedelta(0)


class InvocationDeadlineContract:
    @pytest.fixture
    def deadline_with_time_left(self) -> InvocationDeadline:
        raise NotImplementedError

    @pytest.fixture
    def expired_deadline(self) -> InvocationDeadline:
        raise NotImplementedError

    def test_remaining_time_is_positive_while_time_is_left(
        self, deadline_with_time_left: InvocationDeadline
    ) -> None:
        assert deadline_with_time_left.remaining() > NO_TIME

    def test_remaining_time_is_a_timedelta(
        self, deadline_with_time_left: InvocationDeadline
    ) -> None:
        assert isinstance(deadline_with_time_left.remaining(), timedelta)

    def test_remaining_time_is_exactly_zero_once_expired(
        self, expired_deadline: InvocationDeadline
    ) -> None:
        assert expired_deadline.remaining() == NO_TIME

    def test_remaining_time_is_never_negative(
        self,
        deadline_with_time_left: InvocationDeadline,
        expired_deadline: InvocationDeadline,
    ) -> None:
        assert deadline_with_time_left.remaining() >= NO_TIME
        assert expired_deadline.remaining() >= NO_TIME
