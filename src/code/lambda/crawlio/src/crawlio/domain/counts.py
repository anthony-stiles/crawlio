from dataclasses import dataclass
from enum import StrEnum


class RecordCountError(ValueError):
    pass


class RecordCountQuality(StrEnum):
    EXACT = "exact"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class RecordCount:
    value: int | None
    quality: RecordCountQuality

    def __post_init__(self) -> None:
        if self.quality is RecordCountQuality.UNKNOWN:
            self._require_no_value()
            return
        self._require_integer_value()
        self._require_non_negative_value()

    @classmethod
    def exact(cls, value: int) -> RecordCount:
        return cls(value, RecordCountQuality.EXACT)

    @classmethod
    def estimated(cls, value: int) -> RecordCount:
        return cls(value, RecordCountQuality.ESTIMATED)

    @classmethod
    def unknown(cls) -> RecordCount:
        return cls(None, RecordCountQuality.UNKNOWN)

    def _require_no_value(self) -> None:
        if self.value is not None:
            raise RecordCountError("an unknown record count must not carry a value")

    def _require_integer_value(self) -> None:
        if isinstance(self.value, bool):
            raise RecordCountError(
                f"a {self.quality} record count needs an integer, not {self.value}"
            )

    def _require_non_negative_value(self) -> None:
        if self.value is None or self.value < 0:
            raise RecordCountError(
                f"a {self.quality} record count needs a value of zero or more"
            )
