from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from crawlio.application.time_windowed_layout import TimeWindowedLayout
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.layout import PartitionKey, PartitionLayout

from .application_fixtures import (
    DAILY_LAYOUT,
    HOURLY_LAYOUT,
    NOW,
    REGION_LAYOUT,
    UNPARTITIONED_LAYOUT,
)

UTC_ZONE = ZoneInfo("UTC")
NEW_YORK = ZoneInfo("America/New_York")

YEAR = PartitionKey.hive("year", pattern=r"\d{4}")
MONTH = PartitionKey.hive("month", pattern=r"\d{2}")
DAY = PartitionKey.hive("day", pattern=r"\d{2}")
HOUR = PartitionKey.hive("hour", pattern=r"\d{2}")
REGION = PartitionKey.hive("region")

YEAR_LAYOUT = PartitionLayout((YEAR,))
YEAR_MONTH_LAYOUT = PartitionLayout((YEAR, MONTH))
PLAIN_NAMES_LAYOUT = PartitionLayout((YEAR, MONTH, DAY, HOUR))
UNPATTERNED_LAYOUT = PartitionLayout(
    (PartitionKey.hive("year"), PartitionKey.hive("month"))
)
MIXED_CASE_NAME_LAYOUT = PartitionLayout((PartitionKey("Year", "Year={value}"),))
PADDING_TOLERANT_LAYOUT = PartitionLayout(
    (YEAR, PartitionKey.hive("month", pattern=r"\d{1,2}"))
)

WINDOWABLE_LAYOUTS = [
    pytest.param(HOURLY_LAYOUT, id="hourly"),
    pytest.param(DAILY_LAYOUT, id="daily"),
    pytest.param(YEAR_LAYOUT, id="year-only"),
    pytest.param(YEAR_MONTH_LAYOUT, id="year-and-month"),
    pytest.param(PLAIN_NAMES_LAYOUT, id="plain-time-key-names"),
    pytest.param(UNPATTERNED_LAYOUT, id="time-keys-without-patterns"),
    pytest.param(MIXED_CASE_NAME_LAYOUT, id="mixed-case-key-name"),
    pytest.param(PADDING_TOLERANT_LAYOUT, id="pattern-accepting-zero-padding"),
]
UNWINDOWABLE_LAYOUTS = [
    pytest.param(REGION_LAYOUT, id="non-time-key"),
    pytest.param(UNPARTITIONED_LAYOUT, id="unpartitioned"),
    pytest.param(PartitionLayout((MONTH, YEAR)), id="month-before-year"),
    pytest.param(PartitionLayout((YEAR, DAY, MONTH)), id="day-before-month"),
    pytest.param(PartitionLayout((MONTH,)), id="month-without-year"),
    pytest.param(PartitionLayout((DAY, HOUR)), id="day-and-hour-without-year"),
    pytest.param(PartitionLayout((YEAR, DAY)), id="day-skipping-month"),
    pytest.param(PartitionLayout((YEAR, MONTH, HOUR)), id="hour-skipping-day"),
    pytest.param(PartitionLayout((YEAR, MONTH, REGION)), id="trailing-non-time-key"),
    pytest.param(PartitionLayout((REGION, YEAR)), id="leading-non-time-key"),
    pytest.param(
        PartitionLayout((*HOURLY_LAYOUT.keys, PartitionKey.hive("arrivalminute"))),
        id="more-than-four-keys",
    ),
    pytest.param(
        PartitionLayout((YEAR, PartitionKey.hive("sentyear"))), id="repeated-year"
    ),
    pytest.param(
        PartitionLayout((PartitionKey.hive("year", pattern=r"\d{2}"),)),
        id="year-pattern-rejecting-four-digits",
    ),
    pytest.param(
        PartitionLayout((YEAR, PartitionKey.hive("month", pattern=r"\d{1}"))),
        id="month-pattern-rejecting-zero-padding",
    ),
    pytest.param(
        PartitionLayout((YEAR, MONTH, PartitionKey.hive("day", pattern=r"[a-z]+"))),
        id="day-pattern-rejecting-digits",
    ),
    pytest.param(
        PartitionLayout(
            (YEAR, MONTH, DAY, PartitionKey.hive("hour", pattern=r"\d{3}"))
        ),
        id="hour-pattern-rejecting-two-digits",
    ),
]


def windowed(layout: PartitionLayout) -> TimeWindowedLayout:
    result = TimeWindowedLayout.of(layout)
    assert result is not None

    return result


def moment(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def values_between(
    layout: PartitionLayout,
    start: datetime,
    end: datetime,
    zone: ZoneInfo = UTC_ZONE,
) -> tuple[PartitionValues, ...]:
    return windowed(layout).values_between(start, end, zone)


class LocalClock:
    def __init__(self, zone_name: str) -> None:
        self.zone = ZoneInfo(zone_name)

    def at(
        self,
        month: int,
        day: int,
        hour: int,
        minute: int = 0,
        year: int = 2026,
        fold: int = 0,
    ) -> datetime:
        local = datetime(year, month, day, hour, minute, tzinfo=self.zone, fold=fold)

        return local.astimezone(UTC)


KOLKATA = LocalClock("Asia/Kolkata")
KATHMANDU = LocalClock("Asia/Kathmandu")
ADELAIDE = LocalClock("Australia/Adelaide")
LORD_HOWE = LocalClock("Australia/Lord_Howe")


def hourly(
    month: int, day: int, *hours: int, year: int = 2026
) -> tuple[PartitionValues, ...]:
    return tuple(
        (str(year), f"{month:02d}", f"{day:02d}", f"{hour:02d}") for hour in hours
    )


def daily(month: int, *days: int, year: int = 2026) -> tuple[PartitionValues, ...]:
    return tuple((str(year), f"{month:02d}", f"{day:02d}") for day in days)


def monthly(year: int, *months: int) -> tuple[PartitionValues, ...]:
    return tuple((str(year), f"{month:02d}") for month in months)


def yearly(*years: int) -> tuple[PartitionValues, ...]:
    return tuple((str(year),) for year in years)


KOLKATA_HOURLY_WINDOWS = [
    pytest.param(
        KOLKATA.at(10, 28, 14, 40),
        KOLKATA.at(10, 28, 16, 15),
        hourly(10, 28, 14, 15, 16),
        id="ends-mid-hour-two-hours-after-the-start-hour",
    ),
    pytest.param(
        KOLKATA.at(10, 28, 16, 15),
        KOLKATA.at(10, 28, 16, 50),
        hourly(10, 28, 16),
        id="inside-a-single-local-hour",
    ),
    pytest.param(
        KOLKATA.at(10, 28, 14, 15),
        KOLKATA.at(10, 28, 16, 0),
        hourly(10, 28, 14, 15, 16),
        id="ends-exactly-on-the-hour",
    ),
    pytest.param(
        KOLKATA.at(10, 28, 15, 0),
        KOLKATA.at(10, 28, 15, 45),
        hourly(10, 28, 15),
        id="starts-exactly-on-the-hour",
    ),
    pytest.param(
        KOLKATA.at(10, 28, 15, 0),
        KOLKATA.at(10, 28, 16, 0),
        hourly(10, 28, 15, 16),
        id="starts-and-ends-exactly-on-the-hour",
    ),
    pytest.param(
        KOLKATA.at(10, 28, 23, 30),
        KOLKATA.at(10, 29, 1, 10),
        hourly(10, 28, 23) + hourly(10, 29, 0, 1),
        id="crosses-local-midnight",
    ),
]
KOLKATA_ZERO_LENGTH_WINDOWS = [
    pytest.param(KOLKATA.at(10, 28, 14, 59), hourly(10, 28, 14), id="14-59"),
    pytest.param(KOLKATA.at(10, 28, 15, 0), hourly(10, 28, 15), id="15-00"),
    pytest.param(KOLKATA.at(10, 28, 15, 29), hourly(10, 28, 15), id="15-29"),
    pytest.param(KOLKATA.at(10, 28, 15, 30), hourly(10, 28, 15), id="15-30"),
    pytest.param(KOLKATA.at(10, 28, 15, 59), hourly(10, 28, 15), id="15-59"),
    pytest.param(KOLKATA.at(10, 28, 16, 0), hourly(10, 28, 16), id="16-00"),
    pytest.param(KOLKATA.at(10, 28, 16, 15), hourly(10, 28, 16), id="16-15"),
    pytest.param(KOLKATA.at(10, 29, 0, 0), hourly(10, 29, 0), id="local-midnight"),
]
KATHMANDU_HOURLY_WINDOWS = [
    pytest.param(
        KATHMANDU.at(10, 28, 15, 5),
        KATHMANDU.at(10, 28, 16, 35),
        hourly(10, 28, 15, 16),
        id="ends-mid-hour-after-the-start-hour",
    ),
    pytest.param(
        KATHMANDU.at(10, 28, 15, 0),
        KATHMANDU.at(10, 28, 15, 25),
        hourly(10, 28, 15),
        id="inside-a-single-local-hour",
    ),
    pytest.param(
        KATHMANDU.at(10, 28, 14, 50),
        KATHMANDU.at(10, 28, 16, 20),
        hourly(10, 28, 14, 15, 16),
        id="starts-and-ends-mid-hour",
    ),
    pytest.param(
        KATHMANDU.at(10, 28, 23, 10),
        KATHMANDU.at(10, 29, 0, 50),
        hourly(10, 28, 23) + hourly(10, 29, 0),
        id="crosses-local-midnight",
    ),
]
KATHMANDU_ZERO_LENGTH_WINDOWS = [
    pytest.param(KATHMANDU.at(10, 28, 15, 59), hourly(10, 28, 15), id="15-59"),
    pytest.param(KATHMANDU.at(10, 28, 16, 0), hourly(10, 28, 16), id="16-00"),
    pytest.param(KATHMANDU.at(10, 28, 16, 5), hourly(10, 28, 16), id="16-05"),
    pytest.param(KATHMANDU.at(10, 28, 16, 59), hourly(10, 28, 16), id="16-59"),
    pytest.param(KATHMANDU.at(10, 28, 17, 0), hourly(10, 28, 17), id="17-00"),
]
LOCAL_CALENDAR_BOUNDARY_WINDOWS = [
    pytest.param(
        DAILY_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(10, 28, 23, 30),
        KOLKATA.at(10, 29, 0, 15),
        daily(10, 28, 29),
        id="kolkata-days-around-local-midnight",
    ),
    pytest.param(
        DAILY_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(10, 29, 0, 0),
        KOLKATA.at(10, 29, 1, 30),
        daily(10, 29),
        id="kolkata-day-starting-exactly-at-local-midnight",
    ),
    pytest.param(
        DAILY_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(10, 28, 22, 30),
        KOLKATA.at(10, 29, 0, 0),
        daily(10, 28, 29),
        id="kolkata-days-ending-exactly-at-local-midnight",
    ),
    pytest.param(
        DAILY_LAYOUT,
        KATHMANDU.zone,
        KATHMANDU.at(10, 28, 23, 45),
        KATHMANDU.at(10, 29, 0, 15),
        daily(10, 28, 29),
        id="kathmandu-days-around-local-midnight",
    ),
    pytest.param(
        DAILY_LAYOUT,
        KATHMANDU.zone,
        KATHMANDU.at(10, 29, 0, 0),
        KATHMANDU.at(10, 29, 1, 15),
        daily(10, 29),
        id="kathmandu-day-starting-exactly-at-local-midnight",
    ),
    pytest.param(
        YEAR_MONTH_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(10, 31, 23, 30),
        KOLKATA.at(11, 1, 0, 15),
        monthly(2026, 10, 11),
        id="kolkata-months-around-local-month-end",
    ),
    pytest.param(
        YEAR_MONTH_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(11, 1, 0, 0),
        KOLKATA.at(11, 1, 6, 0),
        monthly(2026, 11),
        id="kolkata-month-starting-exactly-at-local-month-start",
    ),
    pytest.param(
        YEAR_MONTH_LAYOUT,
        KATHMANDU.zone,
        KATHMANDU.at(10, 31, 23, 50),
        KATHMANDU.at(11, 1, 0, 10),
        monthly(2026, 10, 11),
        id="kathmandu-months-around-local-month-end",
    ),
    pytest.param(
        YEAR_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(12, 31, 23, 30),
        KOLKATA.at(1, 1, 0, 15, year=2027),
        yearly(2026, 2027),
        id="kolkata-years-around-local-new-year",
    ),
    pytest.param(
        YEAR_LAYOUT,
        KOLKATA.zone,
        KOLKATA.at(1, 1, 0, 0, year=2027),
        KOLKATA.at(1, 1, 7, 0, year=2027),
        yearly(2027),
        id="kolkata-year-starting-exactly-at-local-new-year",
    ),
]
ADELAIDE_HOURLY_WINDOWS = [
    pytest.param(
        ADELAIDE.at(10, 4, 1, 15),
        ADELAIDE.at(10, 4, 4, 15),
        hourly(10, 4, 1, 3, 4),
        id="skips-the-local-hour-that-does-not-exist-when-clocks-go-forward",
    ),
    pytest.param(
        ADELAIDE.at(10, 4, 0, 45),
        ADELAIDE.at(10, 4, 3, 20),
        hourly(10, 4, 0, 1, 3),
        id="starts-before-the-gap-and-ends-just-after-it",
    ),
    pytest.param(
        ADELAIDE.at(4, 5, 1, 40),
        ADELAIDE.at(4, 5, 3, 40),
        hourly(4, 5, 1, 2, 3),
        id="lists-the-repeated-local-hour-once-when-clocks-go-back",
    ),
    pytest.param(
        ADELAIDE.at(4, 5, 2, 10),
        ADELAIDE.at(4, 5, 2, 40, fold=1),
        hourly(4, 5, 2),
        id="inside-the-repeated-local-hour",
    ),
    pytest.param(
        ADELAIDE.at(9, 16, 10, 10),
        ADELAIDE.at(9, 16, 12, 20),
        hourly(9, 16, 10, 11, 12),
        id="in-standard-time-with-a-half-hour-offset",
    ),
    pytest.param(
        ADELAIDE.at(12, 15, 10, 10),
        ADELAIDE.at(12, 15, 12, 20),
        hourly(12, 15, 10, 11, 12),
        id="in-daylight-time-with-a-half-hour-offset",
    ),
]
ADELAIDE_DAILY_WINDOWS = [
    pytest.param(
        ADELAIDE.at(9, 16, 0, 0),
        ADELAIDE.at(9, 16, 1, 30),
        daily(9, 16),
        id="day-starting-exactly-at-local-midnight-in-standard-time",
    ),
    pytest.param(
        ADELAIDE.at(12, 15, 23, 30),
        ADELAIDE.at(12, 16, 0, 15),
        daily(12, 15, 16),
        id="days-around-local-midnight-in-daylight-time",
    ),
    pytest.param(
        ADELAIDE.at(10, 3, 21, 30),
        ADELAIDE.at(10, 5, 0, 15),
        daily(10, 3, 4, 5),
        id="days-across-the-change-to-daylight-time",
    ),
    pytest.param(
        ADELAIDE.at(10, 4, 0, 0),
        ADELAIDE.at(10, 4, 1, 30),
        daily(10, 4),
        id="day-of-the-change-to-daylight-time",
    ),
]
LORD_HOWE_HOURLY_WINDOWS = [
    pytest.param(
        LORD_HOWE.at(10, 4, 1, 30),
        LORD_HOWE.at(10, 4, 3, 40),
        hourly(10, 4, 1, 2, 3),
        id="lists-the-local-hour-shortened-to-half-an-hour-when-clocks-go-forward",
    ),
    pytest.param(
        LORD_HOWE.at(4, 5, 1, 0),
        LORD_HOWE.at(4, 5, 2, 10),
        hourly(4, 5, 1, 2),
        id="lists-the-half-repeated-local-hour-once-when-clocks-go-back",
    ),
    pytest.param(
        LORD_HOWE.at(4, 5, 1, 35),
        LORD_HOWE.at(4, 5, 1, 45, fold=1),
        hourly(4, 5, 1),
        id="inside-the-half-repeated-local-hour",
    ),
    pytest.param(
        LORD_HOWE.at(7, 16, 10, 10),
        LORD_HOWE.at(7, 16, 12, 20),
        hourly(7, 16, 10, 11, 12),
        id="in-standard-time-with-a-half-hour-offset",
    ),
]
LORD_HOWE_DAILY_WINDOWS = [
    pytest.param(
        LORD_HOWE.at(7, 16, 0, 0),
        LORD_HOWE.at(7, 16, 1, 0),
        daily(7, 16),
        id="day-starting-exactly-at-local-midnight-in-standard-time",
    ),
    pytest.param(
        LORD_HOWE.at(10, 4, 0, 0),
        LORD_HOWE.at(10, 5, 0, 0),
        daily(10, 4, 5),
        id="day-of-the-change-to-daylight-time-and-the-next-one",
    ),
]


class TestTimeWindowedLayoutRecognition:
    @pytest.mark.parametrize("layout", WINDOWABLE_LAYOUTS)
    def test_recognises_a_layout_of_leading_time_keys_that_fit_zero_padded_values(
        self, layout: PartitionLayout
    ) -> None:
        recognised = TimeWindowedLayout.of(layout)

        assert recognised is not None

    @pytest.mark.parametrize("layout", UNWINDOWABLE_LAYOUTS)
    def test_declines_a_layout_that_cannot_be_enumerated_by_time(
        self, layout: PartitionLayout
    ) -> None:
        recognised = TimeWindowedLayout.of(layout)

        assert recognised is None


class TestTimeWindowedLayoutHourlyValues:
    def test_lists_every_hour_touched_by_a_three_hour_window(self) -> None:
        values = values_between(HOURLY_LAYOUT, NOW - timedelta(hours=3), NOW)

        assert values == (
            ("2026", "10", "28", "12"),
            ("2026", "10", "28", "13"),
            ("2026", "10", "28", "14"),
            ("2026", "10", "28", "15"),
        )

    def test_includes_the_hour_of_a_window_that_starts_exactly_on_the_hour(
        self,
    ) -> None:
        values = values_between(
            HOURLY_LAYOUT, moment(2026, 10, 28, 14), moment(2026, 10, 28, 15, 59)
        )

        assert values == (
            ("2026", "10", "28", "14"),
            ("2026", "10", "28", "15"),
        )

    def test_includes_the_hour_that_starts_exactly_when_the_window_ends(self) -> None:
        values = values_between(
            HOURLY_LAYOUT, moment(2026, 10, 28, 14, 30), moment(2026, 10, 28, 15)
        )

        assert values == (
            ("2026", "10", "28", "14"),
            ("2026", "10", "28", "15"),
        )

    def test_lists_the_single_hour_of_a_zero_length_window(self) -> None:
        values = values_between(HOURLY_LAYOUT, NOW, NOW)

        assert values == (("2026", "10", "28", "15"),)

    def test_lists_hours_across_midnight_with_zero_padded_components(self) -> None:
        values = values_between(
            HOURLY_LAYOUT, moment(2026, 10, 28, 22, 30), moment(2026, 10, 29, 1, 15)
        )

        assert values == (
            ("2026", "10", "28", "22"),
            ("2026", "10", "28", "23"),
            ("2026", "10", "29", "00"),
            ("2026", "10", "29", "01"),
        )

    def test_lists_hours_across_a_new_year(self) -> None:
        values = values_between(
            HOURLY_LAYOUT, moment(2026, 12, 31, 23, 30), moment(2027, 1, 1, 0, 30)
        )

        assert values == (
            ("2026", "12", "31", "23"),
            ("2027", "01", "01", "00"),
        )

    def test_lists_every_hour_of_a_seventy_two_hour_window_in_ascending_order(
        self,
    ) -> None:
        values = values_between(HOURLY_LAYOUT, NOW - timedelta(hours=72), NOW)

        assert len(values) == 73
        assert values[0] == ("2026", "10", "25", "15")
        assert values[-1] == ("2026", "10", "28", "15")
        assert list(values) == sorted(values)


class TestTimeWindowedLayoutCoarserValues:
    def test_lists_four_days_for_a_seventy_two_hour_window_starting_mid_day(
        self,
    ) -> None:
        values = values_between(DAILY_LAYOUT, NOW - timedelta(hours=72), NOW)

        assert values == (
            ("2026", "10", "25"),
            ("2026", "10", "26"),
            ("2026", "10", "27"),
            ("2026", "10", "28"),
        )

    def test_lists_a_day_once_when_the_window_crosses_midnight(self) -> None:
        values = values_between(
            DAILY_LAYOUT, moment(2026, 10, 27, 23, 30), moment(2026, 10, 28, 0, 30)
        )

        assert values == (("2026", "10", "27"), ("2026", "10", "28"))

    def test_lists_a_day_once_when_the_window_stays_inside_it(self) -> None:
        values = values_between(
            DAILY_LAYOUT, moment(2026, 10, 28, 3), moment(2026, 10, 28, 20)
        )

        assert values == (("2026", "10", "28"),)

    def test_lists_days_across_a_month_boundary(self) -> None:
        values = values_between(
            DAILY_LAYOUT, moment(2026, 10, 31, 20), moment(2026, 11, 1, 4)
        )

        assert values == (("2026", "10", "31"), ("2026", "11", "01"))

    def test_lists_years_across_a_new_year(self) -> None:
        values = values_between(
            YEAR_LAYOUT, moment(2026, 12, 31, 22), moment(2027, 1, 1, 2)
        )

        assert values == (("2026",), ("2027",))

    def test_lists_a_single_year_for_a_window_inside_it(self) -> None:
        values = values_between(YEAR_LAYOUT, NOW - timedelta(hours=72), NOW)

        assert values == (("2026",),)

    def test_lists_months_across_a_month_boundary(self) -> None:
        values = values_between(
            YEAR_MONTH_LAYOUT, moment(2026, 10, 31, 20), moment(2026, 11, 1, 4)
        )

        assert values == (("2026", "10"), ("2026", "11"))


class TestTimeWindowedLayoutTimezones:
    def test_renders_local_hours_for_a_contract_timezone(self) -> None:
        values = values_between(HOURLY_LAYOUT, NOW - timedelta(hours=3), NOW, NEW_YORK)

        assert values == (
            ("2026", "10", "28", "08"),
            ("2026", "10", "28", "09"),
            ("2026", "10", "28", "10"),
            ("2026", "10", "28", "11"),
        )

    def test_renders_the_local_day_when_utc_midnight_has_not_yet_passed_locally(
        self,
    ) -> None:
        start = moment(2026, 10, 28, 3, 30)
        end = moment(2026, 10, 28, 5, 30)

        local_days = values_between(DAILY_LAYOUT, start, end, NEW_YORK)
        utc_days = values_between(DAILY_LAYOUT, start, end)

        assert local_days == (("2026", "10", "27"), ("2026", "10", "28"))
        assert utc_days == (("2026", "10", "28"),)

    def test_lists_a_repeated_local_hour_once_when_clocks_go_back(self) -> None:
        values = values_between(
            HOURLY_LAYOUT,
            moment(2026, 11, 1, 4, 30),
            moment(2026, 11, 1, 7, 30),
            NEW_YORK,
        )

        assert values == (
            ("2026", "11", "01", "00"),
            ("2026", "11", "01", "01"),
            ("2026", "11", "01", "02"),
        )

    def test_skips_the_local_hour_that_does_not_exist_when_clocks_go_forward(
        self,
    ) -> None:
        values = values_between(
            HOURLY_LAYOUT,
            moment(2026, 3, 8, 6, 30),
            moment(2026, 3, 8, 8, 30),
            NEW_YORK,
        )

        assert values == (
            ("2026", "03", "08", "01"),
            ("2026", "03", "08", "03"),
            ("2026", "03", "08", "04"),
        )


class TestTimeWindowedLayoutHalfHourOffsetHours:
    @pytest.mark.parametrize(("start", "end", "expected"), KOLKATA_HOURLY_WINDOWS)
    def test_lists_exactly_the_local_hours_overlapping_the_window(
        self,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(HOURLY_LAYOUT, start, end, KOLKATA.zone)

        assert values == expected

    @pytest.mark.parametrize(("instant", "expected"), KOLKATA_ZERO_LENGTH_WINDOWS)
    def test_lists_the_single_local_hour_of_a_zero_length_window(
        self, instant: datetime, expected: tuple[PartitionValues, ...]
    ) -> None:
        values = values_between(HOURLY_LAYOUT, instant, instant, KOLKATA.zone)

        assert values == expected

    def test_lists_the_local_hours_of_a_recent_window_ending_at_a_whole_local_hour(
        self,
    ) -> None:
        values = values_between(
            HOURLY_LAYOUT, NOW - timedelta(hours=3), NOW, KOLKATA.zone
        )

        assert values == hourly(10, 28, 18, 19, 20, 21)

    def test_lists_each_local_hour_of_a_seventy_two_hour_window_once_in_order(
        self,
    ) -> None:
        values = values_between(
            HOURLY_LAYOUT, NOW - timedelta(hours=72), NOW, KOLKATA.zone
        )

        assert len(values) == 73
        assert values[0] == hourly(10, 25, 21)[0]
        assert values[-1] == hourly(10, 28, 21)[0]
        assert list(values) == sorted(set(values))


class TestTimeWindowedLayoutQuarterHourOffsetHours:
    @pytest.mark.parametrize(("start", "end", "expected"), KATHMANDU_HOURLY_WINDOWS)
    def test_lists_exactly_the_local_hours_overlapping_the_window(
        self,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(HOURLY_LAYOUT, start, end, KATHMANDU.zone)

        assert values == expected

    @pytest.mark.parametrize(("instant", "expected"), KATHMANDU_ZERO_LENGTH_WINDOWS)
    def test_lists_the_single_local_hour_of_a_zero_length_window(
        self, instant: datetime, expected: tuple[PartitionValues, ...]
    ) -> None:
        values = values_between(HOURLY_LAYOUT, instant, instant, KATHMANDU.zone)

        assert values == expected


class TestTimeWindowedLayoutLocalCalendarBoundaries:
    @pytest.mark.parametrize(
        ("layout", "zone", "start", "end", "expected"), LOCAL_CALENDAR_BOUNDARY_WINDOWS
    )
    def test_lists_exactly_the_local_partitions_overlapping_the_window(
        self,
        layout: PartitionLayout,
        zone: ZoneInfo,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(layout, start, end, zone)

        assert values == expected


class TestTimeWindowedLayoutAdelaideDaylightSaving:
    @pytest.mark.parametrize(("start", "end", "expected"), ADELAIDE_HOURLY_WINDOWS)
    def test_lists_exactly_the_local_hours_overlapping_the_window(
        self,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(HOURLY_LAYOUT, start, end, ADELAIDE.zone)

        assert values == expected

    @pytest.mark.parametrize(("start", "end", "expected"), ADELAIDE_DAILY_WINDOWS)
    def test_lists_exactly_the_local_days_overlapping_the_window(
        self,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(DAILY_LAYOUT, start, end, ADELAIDE.zone)

        assert values == expected


class TestTimeWindowedLayoutLordHoweDaylightSaving:
    @pytest.mark.parametrize(("start", "end", "expected"), LORD_HOWE_HOURLY_WINDOWS)
    def test_lists_exactly_the_local_hours_overlapping_the_window(
        self,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(HOURLY_LAYOUT, start, end, LORD_HOWE.zone)

        assert values == expected

    @pytest.mark.parametrize(("start", "end", "expected"), LORD_HOWE_DAILY_WINDOWS)
    def test_lists_exactly_the_local_days_overlapping_the_window(
        self,
        start: datetime,
        end: datetime,
        expected: tuple[PartitionValues, ...],
    ) -> None:
        values = values_between(DAILY_LAYOUT, start, end, LORD_HOWE.zone)

        assert values == expected
