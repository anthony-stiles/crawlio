import json
import logging
import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from operator import methodcaller
from typing import Never

import pytest
from crawlio.adapters.system import embedded_metrics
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
    MetricSpec,
    MetricUnit,
)

from .test_embedded_metrics import restored_loggers

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
OFFSET = timezone(timedelta(hours=5, minutes=30))
CLOUDWATCH_LIMIT = 2**360
BEYOND_CLOUDWATCH_LIMIT = math.nextafter(float(CLOUDWATCH_LIMIT), math.inf)
STUCK_CHANGES = MetricName.STUCK_CHANGES
RECEIPT_AGE = MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS
OBJECTS_TABLE = MetricDimension.OBJECTS_TABLE
TABLE = MetricDimension.TABLE


class ReadingWithFiniteConversion(float):
    def __float__(self) -> float:
        return 1.0


class ReadingWithNonfiniteConversion(float):
    def __float__(self) -> float:
        return math.nan


class WhitespaceWithNonblankStrip(str):
    def strip(self, chars: str | None = None, /) -> str:
        return "inventory"


@dataclass(frozen=True, slots=True)
class FixedClock:
    moment: datetime

    def now(self) -> datetime:
        return self.moment


def reject_non_json_constant(constant: str) -> Never:
    raise AssertionError(f"Non-JSON numeric constant: {constant}")


def json_object(value: object) -> dict[str, object]:
    assert isinstance(value, dict)

    return value


def only_line(stream: StringIO) -> dict[str, object]:
    [line] = stream.getvalue().splitlines()

    return json_object(json.loads(line, parse_constant=reject_non_json_constant))


def emitter_at(moment: datetime = EPOCH) -> EmbeddedMetrics:
    return EmbeddedMetrics(logging.getLogger(METRICS_LOGGER_NAME), FixedClock(moment))


@pytest.fixture
def metrics_stream() -> Iterator[StringIO]:
    stream = StringIO()
    with restored_loggers():
        JsonLogging(stream, (METRICS_LOGGER_NAME,)).install("WARNING")
        yield stream


class TestEmbeddedMetricsWireFormat:
    @pytest.mark.parametrize(
        "moment",
        [
            pytest.param(EPOCH, id="utc"),
            pytest.param(EPOCH.astimezone(OFFSET), id="offset"),
        ],
    )
    def test_renders_the_epoch_and_a_maximum_length_dimension(
        self, metrics_stream: StringIO, moment: datetime
    ) -> None:
        text = '"' + "\\" + "x" * 1022

        emitter_at(moment).record(RECEIPT_AGE, 1.25, {OBJECTS_TABLE: text})

        entry = only_line(metrics_stream)
        metadata = json_object(entry["_aws"])
        assert type(metadata["Timestamp"]) is int
        assert metadata["Timestamp"] == 0
        assert metadata["CloudWatchMetrics"] == [
            {
                "Namespace": METRIC_NAMESPACE,
                "Dimensions": [[OBJECTS_TABLE.value]],
                "Metrics": [
                    {"Name": RECEIPT_AGE.value, "Unit": MetricUnit.SECONDS.value}
                ],
            }
        ]
        assert entry[OBJECTS_TABLE.value] == text
        assert entry[RECEIPT_AGE.value] == 1.25

    def test_uses_catalog_dimension_order_instead_of_mapping_insertion_order(
        self, metrics_stream: StringIO, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = MetricSpec(
            RECEIPT_AGE, MetricUnit.SECONDS, (TABLE, OBJECTS_TABLE), False
        )
        monkeypatch.setattr(embedded_metrics, "METRIC_CATALOG", {RECEIPT_AGE: spec})

        emitter_at().record(
            RECEIPT_AGE, 1, {OBJECTS_TABLE: "example-objects", TABLE: "inventory"}
        )

        entry = only_line(metrics_stream)
        directives = json_object(entry["_aws"])["CloudWatchMetrics"]
        assert isinstance(directives, list)
        [directive] = directives
        assert json_object(directive)["Dimensions"] == [
            [TABLE.value, OBJECTS_TABLE.value]
        ]
        assert entry[TABLE.value] == "inventory"
        assert entry[OBJECTS_TABLE.value] == "example-objects"


class TestMetricValues:
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(10**400, id="oversized-int"),
            pytest.param(BEYOND_CLOUDWATCH_LIMIT, id="above-cloudwatch-limit"),
            pytest.param(-BEYOND_CLOUDWATCH_LIMIT, id="below-cloudwatch-limit"),
        ],
    )
    def test_rejects_out_of_range_values(
        self, metrics_stream: StringIO, value: int | float
    ) -> None:
        with pytest.raises(EmbeddedMetricsError):
            emitter_at().record(STUCK_CHANGES, value)

        assert metrics_stream.getvalue() == ""

    @pytest.mark.parametrize("value", [-CLOUDWATCH_LIMIT, CLOUDWATCH_LIMIT])
    def test_writes_in_range_signed_integers(
        self, metrics_stream: StringIO, value: int
    ) -> None:
        emitter_at().record(STUCK_CHANGES, value)

        assert only_line(metrics_stream)[STUCK_CHANGES.value] == value

    def test_allows_a_negative_value_in_the_generic_emitter(
        self, metrics_stream: StringIO
    ) -> None:
        emitter_at().record(STUCK_CHANGES, -1)

        assert only_line(metrics_stream)[STUCK_CHANGES.value] == -1

    def test_preserves_negative_zero_in_json(self, metrics_stream: StringIO) -> None:
        emitter_at().record(STUCK_CHANGES, -0.0)

        target = only_line(metrics_stream)[STUCK_CHANGES.value]
        assert type(target) is float
        assert target == 0.0
        assert math.copysign(1, target) == -1.0

    def test_rejects_nonfinite_float_subclass_despite_finite_conversion(
        self, metrics_stream: StringIO
    ) -> None:
        with pytest.raises(EmbeddedMetricsError):
            emitter_at().record(STUCK_CHANGES, ReadingWithFiniteConversion(math.inf))

        assert metrics_stream.getvalue() == ""

    def test_writes_finite_float_subclass_despite_nonfinite_conversion(
        self, metrics_stream: StringIO
    ) -> None:
        emitter_at().record(STUCK_CHANGES, ReadingWithNonfiniteConversion(1.25))

        assert only_line(metrics_stream)[STUCK_CHANGES.value] == 1.25

    def test_rejects_a_convertible_non_float_scalar(
        self, metrics_stream: StringIO
    ) -> None:
        record = methodcaller("record", STUCK_CHANGES, Decimal("1.25"))

        with pytest.raises(EmbeddedMetricsError):
            record(emitter_at())

        assert metrics_stream.getvalue() == ""


class TestMetricDimensions:
    @pytest.mark.parametrize(
        "dimensions",
        [
            pytest.param({OBJECTS_TABLE: 1}, id="non-string-dimension-value"),
            pytest.param(
                {OBJECTS_TABLE: "example-objects", "Unexpected": "inventory"},
                id="unexpected-key",
            ),
            pytest.param({OBJECTS_TABLE.value: "example-objects"}, id="lookalike-key"),
            pytest.param(
                {OBJECTS_TABLE: WhitespaceWithNonblankStrip("  ")},
                id="whitespace-subclass",
            ),
        ],
    )
    def test_rejects_invalid_dimensions_without_logging(
        self, metrics_stream: StringIO, dimensions: object
    ) -> None:
        record = methodcaller("record", RECEIPT_AGE, 1, dimensions)

        with pytest.raises(EmbeddedMetricsError):
            record(emitter_at())

        assert metrics_stream.getvalue() == ""


class TestMetricClock:
    def test_rejects_a_naive_clock_reading_without_logging(
        self, metrics_stream: StringIO
    ) -> None:
        metrics = emitter_at(EPOCH.replace(tzinfo=None))

        with pytest.raises(EmbeddedMetricsError):
            metrics.record(STUCK_CHANGES, 1)

        assert metrics_stream.getvalue() == ""


class TestRepeatedLoggingInstall:
    def test_writes_each_metric_once_to_the_current_sink(self) -> None:
        previous_stream = StringIO()
        current_stream = StringIO()
        metrics = emitter_at()
        with restored_loggers():
            JsonLogging(previous_stream, (METRICS_LOGGER_NAME,)).install("WARNING")
            current_logging = JsonLogging(current_stream, (METRICS_LOGGER_NAME,))
            current_logging.install("WARNING")
            current_logging.install("ERROR")

            metrics.record(STUCK_CHANGES, 0)

        assert previous_stream.getvalue() == ""
        entry = only_line(current_stream)
        assert entry["level"] == "INFO"
        assert entry["logger"] == METRICS_LOGGER_NAME
        assert entry[STUCK_CHANGES.value] == 0
