from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from crawlio.domain.catalog import PartitionValues
from crawlio.domain.layout import LayoutMismatch, PartitionLayout

QUARTER_HOUR_MINUTES = 15
QUARTER_HOUR = timedelta(minutes=QUARTER_HOUR_MINUTES)
ZERO_PADDED_SAMPLE = datetime(2000, 1, 1, 0, tzinfo=UTC)


class TimeComponent(StrEnum):
    YEAR = "year"
    MONTH = "month"
    DAY = "day"
    HOUR = "hour"

    def is_named_by(self, key_name: str) -> bool:
        return key_name.lower().endswith(self.value)

    def render(self, moment: datetime) -> str:
        match self:
            case TimeComponent.YEAR:
                return f"{moment.year:04d}"
            case TimeComponent.MONTH:
                return f"{moment.month:02d}"
            case TimeComponent.DAY:
                return f"{moment.day:02d}"
            case TimeComponent.HOUR:
                return f"{moment.hour:02d}"


@dataclass(frozen=True, slots=True)
class TimeWindowedLayout:
    components: tuple[TimeComponent, ...]

    @classmethod
    def of(cls, layout: PartitionLayout) -> TimeWindowedLayout | None:
        components = tuple(TimeComponent)[: len(layout.keys)]
        if not components or not cls._keys_are_named_by(layout, components):
            return None
        windowed = cls(components)

        return windowed if windowed._fits(layout) else None

    def values_between(
        self, start: datetime, end: datetime, timezone: ZoneInfo
    ) -> tuple[PartitionValues, ...]:
        values = (
            self._render(instant.astimezone(timezone))
            for instant in self._instants_on_quarter_hours(start, end)
        )

        return tuple(dict.fromkeys(values))

    @staticmethod
    def _keys_are_named_by(
        layout: PartitionLayout, components: tuple[TimeComponent, ...]
    ) -> bool:
        return len(layout.keys) == len(components) and all(
            component.is_named_by(key.name)
            for key, component in zip(layout.keys, components, strict=True)
        )

    def _fits(self, layout: PartitionLayout) -> bool:
        try:
            layout.render(self._render(ZERO_PADDED_SAMPLE))
        except LayoutMismatch:
            return False

        return True

    def _render(self, moment: datetime) -> PartitionValues:
        return tuple(component.render(moment) for component in self.components)

    @classmethod
    def _instants_on_quarter_hours(
        cls, start: datetime, end: datetime
    ) -> Iterator[datetime]:
        instant = start
        while instant <= end:
            yield instant
            instant = cls._next_quarter_hour(instant)

    @staticmethod
    def _next_quarter_hour(instant: datetime) -> datetime:
        utc = instant.astimezone(UTC)
        quarter_minute = utc.minute - utc.minute % QUARTER_HOUR_MINUTES

        return (
            utc.replace(minute=quarter_minute, second=0, microsecond=0) + QUARTER_HOUR
        )
