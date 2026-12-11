from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import Final

from crawlio.domain.file_format import CsvFormat, FileFormat, JsonFormat, ParquetFormat
from crawlio.domain.hive_types import CharType, DecimalType, HiveType, PrimitiveType


class Reader(StrEnum):
    UNKNOWN = "unknown"
    ATHENA_V3 = "athena-v3"
    SPARK_3_5 = "spark-3.5"
    SPARK_4 = "spark-4"
    HIVE_3 = "hive-3"


_READER_VALUES: Final = frozenset(reader.value for reader in Reader)
_KNOWN_READERS_HINT: Final = (
    f"known readers: {', '.join(reader.value for reader in Reader)}"
)


class ReaderSetError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ReaderSet:
    readers: tuple[Reader, ...]

    def __post_init__(self) -> None:
        self._require_readers()
        self._require_only_readers()
        self._require_no_duplicates()
        self._require_unknown_alone()
        object.__setattr__(
            self,
            "readers",
            tuple(reader for reader in Reader if reader in self.readers),
        )

    @classmethod
    def unknown(cls) -> ReaderSet:
        return cls((Reader.UNKNOWN,))

    @classmethod
    def from_names(cls, names: Iterable[str]) -> ReaderSet:
        listed = tuple(names)
        cls._require_known_names(listed)

        return cls(tuple(Reader(name) for name in listed))

    @property
    def is_unknown(self) -> bool:
        return self.readers == (Reader.UNKNOWN,)

    def __iter__(self) -> Iterator[Reader]:
        return iter(self.readers)

    def _require_readers(self) -> None:
        if not self.readers:
            raise ReaderSetError("a reader set must list at least one reader")

    @staticmethod
    def _require_known_names(names: tuple[str, ...]) -> None:
        unrecognised = [name for name in names if name not in _READER_VALUES]
        if unrecognised:
            raise ReaderSetError(
                f"unrecognised reader names {unrecognised}; {_KNOWN_READERS_HINT}"
            )

    def _require_only_readers(self) -> None:
        non_readers = [
            member for member in self.readers if not isinstance(member, Reader)
        ]
        if non_readers:
            raise ReaderSetError(f"not readers: {non_readers}; {_KNOWN_READERS_HINT}")

    def _require_no_duplicates(self) -> None:
        duplicates = sorted(
            {reader for reader in self.readers if self.readers.count(reader) > 1}
        )
        if duplicates:
            raise ReaderSetError(
                f"duplicate readers: {[reader.value for reader in duplicates]}"
            )

    def _require_unknown_alone(self) -> None:
        if Reader.UNKNOWN in self.readers and len(self.readers) > 1:
            raise ReaderSetError("unknown cannot be combined with named readers")


UNKNOWN_READERS: Final = ReaderSet.unknown()


@dataclass(frozen=True, slots=True)
class CompatibilityVerdict:
    safe: bool
    reason: str | None


class _Safety(Enum):
    SAFE = "safe"
    UNSAFE = "unsafe"
    VERIFY = "verify"


class _Widening(Enum):
    SMALL_INTEGER = "tinyint/smallint/int to a wider tinyint/smallint/int"
    TO_BIGINT = "tinyint/smallint/int to bigint"
    FLOAT_TO_DOUBLE = "float to double"
    DECIMAL = "decimal to a wider decimal"
    VARCHAR = "varchar(n) to varchar(m > n) or string"
    CHAR = "char(n) to anything"


_SAFE = _Safety.SAFE
_UNSAFE = _Safety.UNSAFE
_VERIFY = _Safety.VERIFY

_PRIMITIVE_WIDENINGS: Final[Mapping[tuple[str, str], _Widening]] = {
    ("tinyint", "smallint"): _Widening.SMALL_INTEGER,
    ("tinyint", "int"): _Widening.SMALL_INTEGER,
    ("smallint", "int"): _Widening.SMALL_INTEGER,
    ("tinyint", "bigint"): _Widening.TO_BIGINT,
    ("smallint", "bigint"): _Widening.TO_BIGINT,
    ("int", "bigint"): _Widening.TO_BIGINT,
    ("float", "double"): _Widening.FLOAT_TO_DOUBLE,
}


def _reader_safety(
    *,
    athena_v3: _Safety,
    spark_3_5: _Safety,
    spark_4: _Safety,
    hive_3: _Safety,
    unknown: _Safety = _UNSAFE,
) -> Mapping[Reader, _Safety]:
    return {
        Reader.ATHENA_V3: athena_v3,
        Reader.SPARK_3_5: spark_3_5,
        Reader.SPARK_4: spark_4,
        Reader.HIVE_3: hive_3,
        Reader.UNKNOWN: unknown,
    }


_EVERY_READER_SAFE = _reader_safety(
    athena_v3=_SAFE, spark_3_5=_SAFE, spark_4=_SAFE, hive_3=_SAFE, unknown=_SAFE
)
_EVERY_NAMED_READER_SAFE = _reader_safety(
    athena_v3=_SAFE, spark_3_5=_SAFE, spark_4=_SAFE, hive_3=_SAFE
)
_NO_READER_SAFE = _reader_safety(
    athena_v3=_UNSAFE, spark_3_5=_UNSAFE, spark_4=_UNSAFE, hive_3=_UNSAFE
)

_PARQUET_SAFETY: Final[Mapping[_Widening, Mapping[Reader, _Safety]]] = {
    _Widening.SMALL_INTEGER: _EVERY_READER_SAFE,
    _Widening.TO_BIGINT: _reader_safety(
        athena_v3=_SAFE, spark_3_5=_UNSAFE, spark_4=_SAFE, hive_3=_VERIFY
    ),
    _Widening.FLOAT_TO_DOUBLE: _reader_safety(
        athena_v3=_SAFE, spark_3_5=_UNSAFE, spark_4=_SAFE, hive_3=_VERIFY
    ),
    _Widening.DECIMAL: _reader_safety(
        athena_v3=_VERIFY, spark_3_5=_UNSAFE, spark_4=_SAFE, hive_3=_VERIFY
    ),
    _Widening.VARCHAR: _EVERY_NAMED_READER_SAFE,
    _Widening.CHAR: _NO_READER_SAFE,
}
_TEXT_SAFETY: Final[Mapping[_Widening, Mapping[Reader, _Safety]]] = {
    _Widening.SMALL_INTEGER: _EVERY_READER_SAFE,
    _Widening.TO_BIGINT: _EVERY_NAMED_READER_SAFE,
    _Widening.FLOAT_TO_DOUBLE: _EVERY_NAMED_READER_SAFE,
    _Widening.DECIMAL: _EVERY_NAMED_READER_SAFE,
    _Widening.VARCHAR: _EVERY_NAMED_READER_SAFE,
    _Widening.CHAR: _NO_READER_SAFE,
}


def _is_wider_decimal(file_type: DecimalType, table_type: DecimalType) -> bool:
    file_integral_digits = file_type.precision - file_type.scale
    table_integral_digits = table_type.precision - table_type.scale

    return (
        table_type != file_type
        and table_type.scale >= file_type.scale
        and table_integral_digits >= file_integral_digits
    )


def _classify_widening(file_type: HiveType, table_type: HiveType) -> _Widening | None:
    match file_type, table_type:
        case PrimitiveType(name=file_name), PrimitiveType(name=table_name):
            return _PRIMITIVE_WIDENINGS.get((file_name, table_name))
        case DecimalType() as file_decimal, DecimalType() as table_decimal:
            if _is_wider_decimal(file_decimal, table_decimal):
                return _Widening.DECIMAL

            return None
        case CharType(kind="char"), _:
            return _Widening.CHAR
        case CharType(kind="varchar"), PrimitiveType(name="string"):
            return _Widening.VARCHAR
        case (
            CharType(kind="varchar", length=file_length),
            CharType(kind="varchar", length=table_length),
        ) if table_length > file_length:
            return _Widening.VARCHAR
        case _:
            return None


def _safety_table(storage: FileFormat) -> Mapping[_Widening, Mapping[Reader, _Safety]]:
    if isinstance(storage, ParquetFormat):
        return _PARQUET_SAFETY

    return _TEXT_SAFETY


def _format_name(storage: FileFormat) -> str:
    match storage:
        case ParquetFormat():
            return "parquet"
        case CsvFormat():
            return "csv"
        case JsonFormat():
            return "json"


class ReaderCompatibility:
    def verdict(
        self,
        storage: FileFormat,
        file_type: HiveType,
        table_type: HiveType,
        readers: ReaderSet,
    ) -> CompatibilityVerdict:
        if self._is_safe(storage, file_type, table_type, readers):
            return CompatibilityVerdict(True, None)

        return CompatibilityVerdict(
            False, self._unsafe_reason(storage, file_type, table_type)
        )

    @staticmethod
    def _is_safe(
        storage: FileFormat,
        file_type: HiveType,
        table_type: HiveType,
        readers: ReaderSet,
    ) -> bool:
        widening = _classify_widening(file_type, table_type)
        if widening is None:
            return False
        safety_by_reader = _safety_table(storage)[widening]

        return all(safety_by_reader[reader] is _SAFE for reader in readers)

    @staticmethod
    def _unsafe_reason(
        storage: FileFormat, file_type: HiveType, table_type: HiveType
    ) -> str:
        return (
            f"readerUnsafe:{_format_name(storage)}:"
            f"{file_type.render()}->{table_type.render()}"
        )
