from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

METRIC_NAMESPACE = "Crawlio"


class MetricName(StrEnum):
    OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS = "OldestPublishingReceiptAgeSeconds"
    STUCK_CHANGES = "StuckChanges"


class MetricUnit(StrEnum):
    SECONDS = "Seconds"
    COUNT = "Count"


class MetricDimension(StrEnum):
    OBJECTS_TABLE = "ObjectsTable"
    TABLE = "Table"


@dataclass(frozen=True, slots=True)
class MetricSpec:
    name: MetricName
    unit: MetricUnit
    dimensions: tuple[MetricDimension, ...]
    per_table: bool


METRIC_CATALOG: Mapping[MetricName, MetricSpec] = MappingProxyType(
    {
        MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS: MetricSpec(
            name=MetricName.OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS,
            unit=MetricUnit.SECONDS,
            dimensions=(MetricDimension.OBJECTS_TABLE,),
            per_table=False,
        ),
        MetricName.STUCK_CHANGES: MetricSpec(
            name=MetricName.STUCK_CHANGES,
            unit=MetricUnit.COUNT,
            dimensions=(),
            per_table=True,
        ),
    }
)
