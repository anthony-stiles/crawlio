import csv
import io
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Self

from crawlio.domain.file_format import CsvFormat, InspectionLimits
from crawlio.domain.hive_types import HiveType, PrimitiveType
from crawlio.domain.schema import Column, Schema, SchemaError
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.formats.text_sample import (
    RegionScan,
    TextRegion,
    TextSample,
    TextSampler,
)
from crawlio.ports.byte_source import ByteSource

STRING_TYPE = PrimitiveType("string")


@dataclass(frozen=True, slots=True)
class CsvRecord:
    fields: tuple[str, ...]
    end_byte: int
    is_complete: bool


class LineFeed:
    def __init__(self, text: str) -> None:
        self._stream = io.StringIO(text, newline="")
        self._text_length = len(text)
        self._last_line = ""
        self.bytes_read = 0
        self.lines_read = 0
        self.is_exhausted = False

    def __iter__(self) -> Self:
        return self

    def __next__(self) -> str:
        line = self._stream.readline()
        if not line:
            self.is_exhausted = True
            raise StopIteration
        self._last_line = line
        self.bytes_read += len(line.encode())
        self.lines_read += 1

        return line

    @property
    def has_terminated_record(self) -> bool:
        if self.is_exhausted:
            return False
        if self._last_line.endswith("\n"):
            return True

        return self._last_line.endswith("\r") and self._has_unread_text

    @property
    def _has_unread_text(self) -> bool:
        return self._stream.tell() < self._text_length


class CsvRecordReader:
    def __init__(self, file_format: CsvFormat) -> None:
        self._delimiter = file_format.delimiter
        self._quote_char = file_format.quote_char

    def records(self, region: TextRegion) -> Iterator[CsvRecord]:
        lines = LineFeed(region.decode())
        reader = self._reader_over(lines)
        while (fields := self._next_fields(reader, lines, region.key)) is not None:
            is_complete = not region.is_cut or lines.has_terminated_record
            yield CsvRecord(tuple(fields), lines.bytes_read, is_complete)

    def _reader_over(self, lines: LineFeed) -> Iterator[list[str]]:
        return csv.reader(
            lines,
            delimiter=self._delimiter,
            quotechar=self._quote_char,
            quoting=csv.QUOTE_NONE if self._quote_char is None else csv.QUOTE_MINIMAL,
        )

    @staticmethod
    def _next_fields(
        reader: Iterator[list[str]], lines: LineFeed, key: str
    ) -> list[str] | None:
        record_start_line = lines.lines_read + 1
        try:
            return next(reader, None)
        except csv.Error as error:
            raise InspectionError(
                f"{key} is not valid CSV at line {record_start_line}: {error}"
            ) from error


class CsvInspector:
    def __init__(
        self, file_format: CsvFormat, columns: Schema, limits: InspectionLimits
    ) -> None:
        self._file_format = file_format
        self._columns = columns
        self._head_bytes = limits.text_head_bytes
        self._sampler = TextSampler(file_format.compression, limits)
        self._reader = CsvRecordReader(file_format)

    def inspect(self, source: ByteSource) -> InspectionResult:
        sample = self._sampler.sample(source)
        if sample.is_empty:
            return InspectionResult.empty(sample.record_count(self._scan))
        schema = self._observed_schema(sample)

        return InspectionResult(schema, sample.record_count(self._scan))

    def _observed_schema(self, sample: TextSample) -> Schema:
        if not self._file_format.has_header:
            return self._columns
        names = self._header_names(sample.window)

        return self._schema_from_header(sample.window.key, names)

    def _header_names(self, window: TextRegion) -> tuple[str, ...]:
        header = next(self._reader.records(window), None)
        if header is None or not header.is_complete:
            raise InspectionError(
                f"{window.key} has no complete header within "
                f"{self._head_bytes} text head bytes"
            )
        if not header.fields:
            raise InspectionError(f"{window.key} has a blank header record")

        return header.fields

    def _schema_from_header(self, key: str, names: tuple[str, ...]) -> Schema:
        columns = tuple(
            Column(name.strip() or f"col{position}", self._type_at(position))
            for position, name in enumerate(names)
        )
        try:
            return Schema(columns)
        except SchemaError as error:
            raise InspectionError(f"{key} has an invalid header: {error}") from error

    def _type_at(self, position: int) -> HiveType:
        if position < len(self._columns.columns):
            return self._columns.columns[position].type

        return STRING_TYPE

    def _scan(self, region: TextRegion) -> RegionScan:
        header_bytes = 0
        data_records = 0
        data_bytes = 0
        for position, record in enumerate(self._complete_records(region)):
            if position < self._file_format.header_lines:
                header_bytes = record.end_byte
            else:
                data_records += 1
                data_bytes = record.end_byte - header_bytes

        return RegionScan(header_bytes, data_records, data_bytes)

    def _complete_records(self, region: TextRegion) -> Iterator[CsvRecord]:
        return (record for record in self._reader.records(region) if record.is_complete)
