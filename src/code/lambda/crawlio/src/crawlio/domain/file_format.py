from dataclasses import dataclass
from enum import StrEnum

LINE_BREAKS = frozenset({"\n", "\r"})
PARQUET_TRAILER_BYTES = 8
VALID_HEADER_LINE_COUNTS = (0, 1)
DEFAULT_WINDOW_BYTES = 64 * 1024
DEFAULT_EXACT_COUNT_MAX_BYTES = 8 * 1024 * 1024


class FileFormatError(ValueError):
    pass


class Compression(StrEnum):
    NONE = "none"
    GZIP = "gzip"


def is_single_inline_character(text: str) -> bool:
    return len(text) == 1 and text not in LINE_BREAKS


def require_integer_not_boolean(name: str, value: int) -> None:
    if isinstance(value, bool):
        raise FileFormatError(f"{name} must be an integer, not {value}")


@dataclass(frozen=True, slots=True)
class ParquetFormat:
    pass


@dataclass(frozen=True, slots=True)
class CsvFormat:
    delimiter: str = ","
    header_lines: int = 1
    quote_char: str | None = None
    compression: Compression = Compression.NONE

    def __post_init__(self) -> None:
        self._require_valid_delimiter()
        self._require_valid_quote_char()
        self._require_valid_header_lines()

    @property
    def has_header(self) -> bool:
        return self.header_lines == 1

    def _require_valid_delimiter(self) -> None:
        if not is_single_inline_character(self.delimiter):
            raise FileFormatError(
                f"delimiter must be one character other than a line break: "
                f"{self.delimiter!r}"
            )

    def _require_valid_quote_char(self) -> None:
        if self.quote_char is None:
            return
        if not is_single_inline_character(self.quote_char):
            raise FileFormatError(
                f"quote character must be one character other than a line break: "
                f"{self.quote_char!r}"
            )
        if self.quote_char == self.delimiter:
            raise FileFormatError(
                f"quote character must differ from the delimiter: {self.delimiter!r}"
            )

    def _require_valid_header_lines(self) -> None:
        require_integer_not_boolean("header lines", self.header_lines)
        if self.header_lines not in VALID_HEADER_LINE_COUNTS:
            raise FileFormatError(
                f"header lines must be 0 or 1, not {self.header_lines}"
            )


@dataclass(frozen=True, slots=True)
class JsonFormat:
    compression: Compression = Compression.NONE


FileFormat = ParquetFormat | CsvFormat | JsonFormat


@dataclass(frozen=True, slots=True)
class InspectionLimits:
    parquet_tail_bytes: int = DEFAULT_WINDOW_BYTES
    text_head_bytes: int = DEFAULT_WINDOW_BYTES
    exact_count_max_bytes: int = DEFAULT_EXACT_COUNT_MAX_BYTES

    def __post_init__(self) -> None:
        self._require_integers()
        if self.parquet_tail_bytes < PARQUET_TRAILER_BYTES:
            raise FileFormatError(
                f"parquet tail must hold the {PARQUET_TRAILER_BYTES} byte trailer: "
                f"{self.parquet_tail_bytes}"
            )
        self._require_at_least("text head bytes", 1, self.text_head_bytes)
        self._require_at_least("exact count max bytes", 1, self.exact_count_max_bytes)

    def _require_integers(self) -> None:
        require_integer_not_boolean("parquet tail bytes", self.parquet_tail_bytes)
        require_integer_not_boolean("text head bytes", self.text_head_bytes)
        require_integer_not_boolean("exact count max bytes", self.exact_count_max_bytes)

    @staticmethod
    def _require_at_least(name: str, minimum: int, value: int) -> None:
        if value < minimum:
            raise FileFormatError(f"{name} must be at least {minimum}: {value}")
