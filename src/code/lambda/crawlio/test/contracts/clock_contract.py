import pytest
from crawlio.ports.clock import Clock


class ClockContract:
    @pytest.fixture
    def clock(self) -> Clock:
        raise NotImplementedError

    def test_now_is_timezone_aware(self, clock: Clock) -> None:
        moment = clock.now()

        assert moment.utcoffset() is not None

    def test_consecutive_calls_never_go_backwards(self, clock: Clock) -> None:
        first = clock.now()
        second = clock.now()

        assert second >= first
