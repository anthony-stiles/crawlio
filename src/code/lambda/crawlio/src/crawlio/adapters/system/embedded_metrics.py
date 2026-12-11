import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

from crawlio.application.metrics import (
    METRIC_CATALOG,
    METRIC_NAMESPACE,
    MetricDimension,
    MetricName,
    MetricSpec,
)
from crawlio.ports.clock import Clock

METRICS_LOGGER_NAME = "crawlio.metrics"
DIRECTIVE_KEY = "_aws"
MAXIMUM_DIMENSION_LENGTH = 1024
CLOUDWATCH_VALUE_LIMIT = 2**360
PRINTABLE_ASCII_TEXT = re.compile(rf"[\x20-\x7e]{{1,{MAXIMUM_DIMENSION_LENGTH}}}")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_MILLISECOND = timedelta(milliseconds=1)
NO_DIMENSIONS: Mapping[MetricDimension, str] = MappingProxyType({})


class EmbeddedMetricsError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _Reading:
    spec: MetricSpec
    value: int | float
    dimensions: Mapping[MetricDimension, str]

    def __post_init__(self) -> None:
        self._require_dimension_members()
        self._require_the_declared_dimensions()
        self._require_printable_dimension_texts()
        self._require_a_number_within_the_cloudwatch_range()

    def fields(self, moment: datetime) -> dict[str, object]:
        dimension_texts = {
            dimension.value: text for dimension, text in self.dimensions.items()
        }

        return {
            DIRECTIVE_KEY: self._directive(moment),
            self.spec.name.value: self.value,
            **dimension_texts,
        }

    def _directive(self, moment: datetime) -> dict[str, object]:
        dimension_names = [dimension.value for dimension in self.spec.dimensions]
        metric = {"Name": self.spec.name.value, "Unit": self.spec.unit.value}

        return {
            "Timestamp": self._epoch_milliseconds(moment),
            "CloudWatchMetrics": [
                {
                    "Namespace": METRIC_NAMESPACE,
                    "Dimensions": [dimension_names],
                    "Metrics": [metric],
                }
            ],
        }

    def _epoch_milliseconds(self, moment: datetime) -> int:
        if moment.utcoffset() is None:
            raise EmbeddedMetricsError(
                f"{self.spec.name.value} needs a timezone-aware clock reading, "
                f"got {moment!r}"
            )

        return (moment - EPOCH) // ONE_MILLISECOND

    def _require_dimension_members(self) -> None:
        for key in self.dimensions:
            if isinstance(key, MetricDimension):
                continue
            raise EmbeddedMetricsError(
                f"{self.spec.name.value} dimension keys must be MetricDimension "
                f"members, got {key!r}"
            )

    def _require_the_declared_dimensions(self) -> None:
        if set(self.dimensions) == set(self.spec.dimensions):
            return
        declared = [dimension.value for dimension in self.spec.dimensions]
        given = [dimension.value for dimension in self.dimensions]
        raise EmbeddedMetricsError(
            f"{self.spec.name.value} takes exactly the dimensions {declared}, "
            f"got {given}"
        )

    def _require_printable_dimension_texts(self) -> None:
        for dimension, text in self.dimensions.items():
            if self._is_printable_text(text):
                continue
            raise EmbeddedMetricsError(
                f"dimension {dimension.value} must be 1 to "
                f"{MAXIMUM_DIMENSION_LENGTH} printable ASCII characters that are not "
                f"only whitespace, got {text!r}"
            )

    def _is_printable_text(self, text: object) -> bool:
        if not isinstance(text, str):
            return False

        return PRINTABLE_ASCII_TEXT.fullmatch(text) is not None and bool(
            str.strip(text)
        )

    def _require_a_number_within_the_cloudwatch_range(self) -> None:
        if self._is_a_number_within_the_cloudwatch_range():
            return
        raise EmbeddedMetricsError(
            f"{self.spec.name.value} must be a finite number between "
            f"-2**360 and 2**360, got {self.value!r}"
        )

    def _is_a_number_within_the_cloudwatch_range(self) -> bool:
        if isinstance(self.value, bool) or not isinstance(self.value, int | float):
            return False

        return -CLOUDWATCH_VALUE_LIMIT <= self.value <= CLOUDWATCH_VALUE_LIMIT


class EmbeddedMetrics:
    def __init__(self, logger: logging.Logger, clock: Clock) -> None:
        self._logger = logger
        self._clock = clock

    def record(
        self,
        name: MetricName,
        value: int | float,
        dimensions: Mapping[MetricDimension, str] = NO_DIMENSIONS,
    ) -> None:
        reading = _Reading(METRIC_CATALOG[name], value, dimensions)
        self._logger.info(name.value, extra=reading.fields(self._clock.now()))
