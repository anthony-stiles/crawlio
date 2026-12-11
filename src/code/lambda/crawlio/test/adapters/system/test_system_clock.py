import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from crawlio.adapters.system.clock import SystemClock
from crawlio.ports.clock import Clock

from ...contracts.clock_contract import ClockContract

NO_OFFSET = timedelta(0)
PAUSE_SECONDS = 0.01
SAMPLE_SIZE = 50
HALF_HOUR_AHEAD_OF_UTC = "IST-5:30"


class TestSystemClock(ClockContract):
    @pytest.fixture
    def clock(self) -> Clock:
        return SystemClock()


class TestSystemClockReadsTheRealTime:
    @pytest.fixture
    def clock(self) -> SystemClock:
        return SystemClock()

    def test_reports_a_datetime(self, clock: SystemClock) -> None:
        moment = clock.now()

        assert isinstance(moment, datetime)

    def test_reports_the_moment_in_utc(self, clock: SystemClock) -> None:
        moment = clock.now()

        assert moment.tzinfo == UTC

    def test_reports_a_moment_with_no_offset_from_utc(self, clock: SystemClock) -> None:
        moment = clock.now()

        assert moment.utcoffset() == NO_OFFSET

    def test_reports_a_moment_between_the_surrounding_real_readings(
        self, clock: SystemClock
    ) -> None:
        before = datetime.now(UTC)

        moment = clock.now()

        after = datetime.now(UTC)
        assert before <= moment <= after

    def test_advances_as_real_time_passes(self, clock: SystemClock) -> None:
        first = clock.now()
        time.sleep(PAUSE_SECONDS)

        second = clock.now()

        assert second > first

    def test_keeps_the_fraction_of_a_second(self, clock: SystemClock) -> None:
        readings = [clock.now() for _ in range(SAMPLE_SIZE)]

        assert any(reading.microsecond for reading in readings)


class TestSystemClockWhenTheLocalZoneIsNotUtc:
    @pytest.fixture
    def local_zone_ahead_of_utc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[None]:
        monkeypatch.setenv("TZ", HALF_HOUR_AHEAD_OF_UTC)
        time.tzset()

        yield

        monkeypatch.undo()
        time.tzset()

    def test_still_reports_the_utc_moment(self, local_zone_ahead_of_utc: None) -> None:
        clock = SystemClock()
        before = datetime.now(UTC)

        moment = clock.now()

        after = datetime.now(UTC)
        assert before <= moment <= after
