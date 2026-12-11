import io
import json
import logging
import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.system.embedded_metrics import (
    METRICS_LOGGER_NAME,
    EmbeddedMetrics,
    EmbeddedMetricsError,
)
from crawlio.adapters.system.json_logging import JsonLogging
from crawlio.application.metrics import (
    METRIC_NAMESPACE,
    MetricDimension,
    MetricName,
    MetricUnit,
)
from hypothesis import given
from hypothesis import strategies as st

INJECTED_LOGGER_NAME = "example.metrics"
MOMENT = datetime(2026, 10, 28, 15, 30, 12, 345_000, tzinfo=UTC)
MOMENT_MILLISECONDS = 1_793_201_412_345
ONE_MINUTE_LATER_MILLISECONDS = 1_793_201_472_345
FIVE_HOURS_BEHIND_UTC = timezone(timedelta(hours=-5))
MOMENT_AT_AN_OFFSET = datetime(
    2026, 10, 28, 10, 30, 12, 345_000, tzinfo=FIVE_HOURS_BEHIND_UTC
)
OBJECTS_TABLE_NAME = "example-objects"
OLDEST_RECEIPT_AGE = 120.5
PRINTABLE_ASCII = "".join(chr(code) for code in range(0x20, 0x7F))
MAXIMUM_DIMENSION_LENGTH = 1024
LOGGERS_TO_RESTORE = ("", "crawlio", METRICS_LOGGER_NAME)
JSON_LINE_KEYS = {"time", "level", "logger", "message", "_aws"}
STUCK_CHANGES_DIRECTIVE: dict[str, object] = {
    "Timestamp": MOMENT_MILLISECONDS,
    "CloudWatchMetrics": [
        {
            "Namespace": METRIC_NAMESPACE,
            "Dimensions": [[]],
            "Metrics": [{"Name": MetricName.STUCK_CHANGES, "Unit": MetricUnit.COUNT}],
        }
    ],
}
OLDEST_RECEIPT_DIRECTIVE: dict[str, object] = {
    "Timestamp": MOMENT_MILLISECONDS,
    "CloudWatchMetrics": [
        {
            "Namespace": METRIC_NAMESPACE,
            "Dimensions": [[MetricDimension.OBJECTS_TABLE]],
            "Metrics": [
                {
                    "Name": MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
                    "Unit": MetricUnit.SECONDS,
                }
            ],
        }
    ],
}
ACCEPTED_DIMENSION_VALUES = [
    pytest.param("x", id="one-character"),
    pytest.param("x" * MAXIMUM_DIMENSION_LENGTH, id="longest"),
    pytest.param(" padded with spaces ", id="padded-with-spaces"),
    pytest.param("example objects: v1/{a,b} (~)", id="punctuation"),
    pytest.param(PRINTABLE_ASCII, id="every-printable-character"),
]
REJECTED_DIMENSION_VALUES = [
    pytest.param("", id="empty"),
    pytest.param(" ", id="space"),
    pytest.param("   ", id="spaces"),
    pytest.param("\t", id="tab"),
    pytest.param(" \t\n ", id="whitespace-mix"),
    pytest.param("x" * (MAXIMUM_DIMENSION_LENGTH + 1), id="too-long"),
    pytest.param("café", id="accented-letter"),
    pytest.param("日本語", id="non-latin-text"),
    pytest.param("rocket 🚀", id="emoji"),
    pytest.param("two\nlines", id="newline"),
    pytest.param("tab\tinside", id="tab-inside"),
    pytest.param("nul\x00inside", id="nul"),
    pytest.param("escape\x1b[0m", id="escape"),
    pytest.param("delete\x7f", id="delete"),
    pytest.param("non-breaking\u00a0space", id="non-breaking-space"),
]
INVALID_DIMENSION_SETS = [
    pytest.param(
        MetricName.STUCK_CHANGES,
        {MetricDimension.TABLE: "inventory"},
        id="table-for-a-metric-that-does-not-list-it",
    ),
    pytest.param(
        MetricName.STUCK_CHANGES,
        {MetricDimension.OBJECTS_TABLE: OBJECTS_TABLE_NAME},
        id="objects-table-for-a-metric-without-dimensions",
    ),
    pytest.param(
        MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
        {
            MetricDimension.OBJECTS_TABLE: OBJECTS_TABLE_NAME,
            MetricDimension.TABLE: "inventory",
        },
        id="an-extra-table-beside-the-objects-table",
    ),
    pytest.param(
        MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
        {MetricDimension.TABLE: "inventory"},
        id="table-instead-of-the-objects-table",
    ),
    pytest.param(
        MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
        {},
        id="no-objects-table",
    ),
]
NOT_FINITE_OR_NOT_A_NUMBER = [
    pytest.param(math.nan, id="nan"),
    pytest.param(math.inf, id="infinity"),
    pytest.param(-math.inf, id="negative-infinity"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
]
FINITE_NUMBERS = st.one_of(
    st.integers(min_value=-(10**9), max_value=10**9),
    st.floats(min_value=-1e9, max_value=1e9, allow_nan=False),
)
ACCEPTABLE_TEXT = st.text(
    alphabet=PRINTABLE_ASCII, min_size=1, max_size=MAXIMUM_DIMENSION_LENGTH
).filter(lambda text: text.strip() != "")
PRINTABLE_PIECE = st.text(alphabet=PRINTABLE_ASCII, max_size=20)
NOT_PRINTABLE_ASCII_CHARACTER = st.one_of(
    st.characters(max_codepoint=0x1F), st.characters(min_codepoint=0x7F)
)
TEXT_WITH_A_FOREIGN_CHARACTER = st.builds(
    lambda before, foreign, after: before + foreign + after,
    PRINTABLE_PIECE,
    NOT_PRINTABLE_ASCII_CHARACTER,
    PRINTABLE_PIECE,
)


class RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class MetricsRig:
    def __init__(self, moment: datetime = MOMENT) -> None:
        self.clock = ManualClock(moment)
        self._handler = RecordingHandler()
        self.logger = logging.Logger(INJECTED_LOGGER_NAME, logging.INFO)
        self.logger.addHandler(self._handler)
        self.metrics = EmbeddedMetrics(self.logger, self.clock)

    @property
    def records(self) -> list[logging.LogRecord]:
        return self._handler.records

    @property
    def record(self) -> logging.LogRecord:
        [record] = self.records

        return record

    @property
    def timestamps(self) -> list[object]:
        return [directive_of(record)["Timestamp"] for record in self.records]

    def member(self, name: str) -> object:
        return vars(self.record)[name]

    def directive(self) -> object:
        return wire_form(self.member("_aws"))

    def record_oldest_receipt(self, text: str = OBJECTS_TABLE_NAME) -> None:
        self.metrics.record(
            MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
            OLDEST_RECEIPT_AGE,
            oldest_receipt_dimensions(text),
        )


def wire_form(value: object) -> object:
    return json.loads(json.dumps(value))


def directive_of(record: logging.LogRecord) -> Mapping[str, object]:
    directive = vars(record)["_aws"]
    assert isinstance(directive, Mapping)

    return directive


def oldest_receipt_dimensions(text: str) -> Mapping[MetricDimension, str]:
    return {MetricDimension.OBJECTS_TABLE: text}


@contextmanager
def restored_loggers() -> Iterator[None]:
    states = [
        (logger, logger.level, logger.handlers[:])
        for logger in map(logging.getLogger, LOGGERS_TO_RESTORE)
    ]
    try:
        yield
    finally:
        for logger, level, handlers in states:
            logger.setLevel(level)
            logger.handlers[:] = handlers


def json_line_of(
    name: MetricName,
    value: int | float,
    dimensions: Mapping[MetricDimension, str] | None = None,
) -> dict[str, object]:
    stream = io.StringIO()
    metrics = EmbeddedMetrics(
        logging.getLogger(METRICS_LOGGER_NAME), ManualClock(MOMENT)
    )
    with restored_loggers():
        JsonLogging(stream, (METRICS_LOGGER_NAME,)).install("INFO")
        metrics.record(name, value, dimensions or {})
    [line] = stream.getvalue().splitlines()
    entry = json.loads(line)
    assert isinstance(entry, dict)

    return entry


class TestRecordingAMetric:
    def test_logs_exactly_one_info_record_on_the_injected_logger(self) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        assert len(rig.records) == 1
        assert rig.record.levelno == logging.INFO
        assert rig.record.name == INJECTED_LOGGER_NAME

    def test_names_the_record_after_the_metric(self) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        assert rig.record.getMessage() == MetricName.STUCK_CHANGES.value

    @pytest.mark.parametrize("value", [0, 7, 2.5])
    def test_puts_the_value_at_the_root_under_the_metric_name(
        self, value: int | float
    ) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, value)

        assert rig.member(MetricName.STUCK_CHANGES.value) == value

    @given(value=FINITE_NUMBERS)
    def test_records_any_finite_number_unchanged(self, value: int | float) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, value)

        assert rig.member(MetricName.STUCK_CHANGES.value) == value

    def test_declares_the_metric_with_its_namespace_unit_and_an_empty_dimension_set(
        self,
    ) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        assert rig.directive() == wire_form(STUCK_CHANGES_DIRECTIVE)

    def test_declares_the_timestamp_in_epoch_milliseconds_of_the_clock(self) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        [timestamp] = rig.timestamps
        assert timestamp == MOMENT_MILLISECONDS
        assert type(timestamp) is int

    def test_declares_the_same_timestamp_for_a_clock_with_a_utc_offset(self) -> None:
        rig = MetricsRig(MOMENT_AT_AN_OFFSET)

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        assert rig.timestamps == [MOMENT_MILLISECONDS]

    def test_reads_the_clock_again_for_every_record(self) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)
        rig.clock.advance(timedelta(minutes=1))
        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        assert rig.timestamps == [MOMENT_MILLISECONDS, ONE_MINUTE_LATER_MILLISECONDS]

    def test_adds_no_dimension_member_to_a_metric_without_dimensions(self) -> None:
        rig = MetricsRig()

        rig.metrics.record(MetricName.STUCK_CHANGES, 3)

        for dimension in MetricDimension:
            assert dimension.value not in vars(rig.record)


class TestRecordingADimensionedMetric:
    def test_declares_the_dimension_in_the_directive(self) -> None:
        rig = MetricsRig()

        rig.record_oldest_receipt()

        assert rig.directive() == wire_form(OLDEST_RECEIPT_DIRECTIVE)

    def test_puts_the_value_and_the_dimension_text_at_the_root(self) -> None:
        rig = MetricsRig()

        rig.record_oldest_receipt()

        name = MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS.value
        assert rig.member(name) == OLDEST_RECEIPT_AGE
        assert rig.member(MetricDimension.OBJECTS_TABLE.value) == OBJECTS_TABLE_NAME

    def test_names_the_record_after_the_metric(self) -> None:
        rig = MetricsRig()

        rig.record_oldest_receipt()

        expected = MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS.value
        assert rig.record.getMessage() == expected

    @pytest.mark.parametrize("text", ACCEPTED_DIMENSION_VALUES)
    def test_accepts_one_to_1024_printable_ascii_characters(self, text: str) -> None:
        rig = MetricsRig()

        rig.record_oldest_receipt(text)

        assert rig.member(MetricDimension.OBJECTS_TABLE.value) == text

    @given(text=ACCEPTABLE_TEXT)
    def test_accepts_any_printable_ascii_text_that_is_not_only_whitespace(
        self, text: str
    ) -> None:
        rig = MetricsRig()

        rig.record_oldest_receipt(text)

        assert rig.member(MetricDimension.OBJECTS_TABLE.value) == text


class TestRejectingAMetric:
    @pytest.mark.parametrize(("name", "dimensions"), INVALID_DIMENSION_SETS)
    def test_rejects_dimensions_that_differ_from_the_catalog(
        self, name: MetricName, dimensions: Mapping[MetricDimension, str]
    ) -> None:
        rig = MetricsRig()

        with pytest.raises(EmbeddedMetricsError):
            rig.metrics.record(name, 3, dimensions)

        assert rig.records == []

    @pytest.mark.parametrize("text", REJECTED_DIMENSION_VALUES)
    def test_rejects_a_dimension_value_that_is_not_printable_ascii_text(
        self, text: str
    ) -> None:
        rig = MetricsRig()

        with pytest.raises(EmbeddedMetricsError):
            rig.record_oldest_receipt(text)

        assert rig.records == []

    @given(text=TEXT_WITH_A_FOREIGN_CHARACTER)
    def test_rejects_any_dimension_value_holding_a_foreign_character(
        self, text: str
    ) -> None:
        rig = MetricsRig()

        with pytest.raises(EmbeddedMetricsError):
            rig.record_oldest_receipt(text)

        assert rig.records == []

    @pytest.mark.parametrize("value", NOT_FINITE_OR_NOT_A_NUMBER)
    def test_rejects_a_value_that_is_not_a_finite_number(
        self, value: int | float
    ) -> None:
        rig = MetricsRig()

        with pytest.raises(EmbeddedMetricsError):
            rig.metrics.record(MetricName.STUCK_CHANGES, value)

        assert rig.records == []

    @pytest.mark.parametrize("value", NOT_FINITE_OR_NOT_A_NUMBER)
    def test_rejects_a_bad_value_of_a_dimensioned_metric(
        self, value: int | float
    ) -> None:
        rig = MetricsRig()

        with pytest.raises(EmbeddedMetricsError):
            rig.metrics.record(
                MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
                value,
                oldest_receipt_dimensions(OBJECTS_TABLE_NAME),
            )

        assert rig.records == []

    def test_records_again_after_a_rejection(self) -> None:
        rig = MetricsRig()
        with pytest.raises(EmbeddedMetricsError):
            rig.metrics.record(MetricName.STUCK_CHANGES, math.nan)

        rig.metrics.record(MetricName.STUCK_CHANGES, 2)

        assert rig.member(MetricName.STUCK_CHANGES.value) == 2


class TestWritingTheJsonLine:
    def test_writes_the_metric_at_the_root_of_one_json_object(self) -> None:
        entry = json_line_of(MetricName.STUCK_CHANGES, 3)

        assert entry["_aws"] == wire_form(STUCK_CHANGES_DIRECTIVE)
        assert entry[MetricName.STUCK_CHANGES.value] == 3

    def test_writes_the_usual_fields_next_to_the_metric(self) -> None:
        entry = json_line_of(MetricName.STUCK_CHANGES, 3)

        assert entry["level"] == "INFO"
        assert entry["logger"] == METRICS_LOGGER_NAME
        assert entry["message"] == MetricName.STUCK_CHANGES.value
        assert set(entry) == JSON_LINE_KEYS | {MetricName.STUCK_CHANGES.value}

    def test_writes_the_dimension_next_to_the_metric(self) -> None:
        name = MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS

        entry = json_line_of(
            name, OLDEST_RECEIPT_AGE, oldest_receipt_dimensions(OBJECTS_TABLE_NAME)
        )

        assert entry["_aws"] == wire_form(OLDEST_RECEIPT_DIRECTIVE)
        assert entry[name.value] == OLDEST_RECEIPT_AGE
        assert entry[MetricDimension.OBJECTS_TABLE.value] == OBJECTS_TABLE_NAME
        assert set(entry) == JSON_LINE_KEYS | {
            name.value,
            MetricDimension.OBJECTS_TABLE.value,
        }
