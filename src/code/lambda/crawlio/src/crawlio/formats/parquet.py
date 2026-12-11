from dataclasses import dataclass
from typing import Protocol

from crawlio.domain.counts import RecordCount
from crawlio.domain.file_format import PARQUET_TRAILER_BYTES, InspectionLimits
from crawlio.domain.schema import Schema
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.ports.byte_source import ByteSource

PARQUET_MAGIC = b"PAR1"
SMALLEST_PARQUET_BYTES = len(PARQUET_MAGIC) + PARQUET_TRAILER_BYTES


@dataclass(frozen=True, slots=True)
class ParquetFooter:
    schema: Schema
    row_count: int


class FooterDecoder(Protocol):
    def decode(self, footer: bytes) -> ParquetFooter: ...


class ParquetInspector:
    def __init__(self, decoder: FooterDecoder, limits: InspectionLimits) -> None:
        self._decoder = decoder
        self._limits = limits

    def inspect(self, source: ByteSource) -> InspectionResult:
        self._require_room_for_a_footer(source)
        tail = self._read_tail(source)
        self._require_trailing_magic(source, tail)
        footer_length = self._declared_footer_length(source, tail)
        footer_and_trailer = self._read_footer_and_trailer(source, tail, footer_length)
        footer = self._decoder.decode(footer_and_trailer[:footer_length])

        return InspectionResult(footer.schema, RecordCount.exact(footer.row_count))

    @staticmethod
    def _require_room_for_a_footer(source: ByteSource) -> None:
        if source.size < SMALLEST_PARQUET_BYTES:
            raise InspectionError(
                f"{source.key} is too small to be a parquet file: {source.size} bytes"
            )

    def _read_tail(self, source: ByteSource) -> bytes:
        tail_length = min(source.size, self._limits.parquet_tail_bytes)

        return source.read_range(source.size - tail_length, tail_length)

    @staticmethod
    def _require_trailing_magic(source: ByteSource, tail: bytes) -> None:
        if not tail.endswith(PARQUET_MAGIC):
            raise InspectionError(f"{source.key} is not a parquet file")

    @staticmethod
    def _declared_footer_length(source: ByteSource, tail: bytes) -> int:
        length_bytes = tail[-PARQUET_TRAILER_BYTES : -len(PARQUET_MAGIC)]
        footer_length = int.from_bytes(length_bytes, "little")
        if footer_length < 1 or footer_length + SMALLEST_PARQUET_BYTES > source.size:
            raise InspectionError(
                f"{source.key} has a corrupt footer length: {footer_length} "
                f"in a {source.size} byte file"
            )

        return footer_length

    @staticmethod
    def _read_footer_and_trailer(
        source: ByteSource, tail: bytes, footer_length: int
    ) -> bytes:
        needed_bytes = footer_length + PARQUET_TRAILER_BYTES
        if len(tail) >= needed_bytes:
            return tail[-needed_bytes:]
        missing_bytes = needed_bytes - len(tail)

        return source.read_range(source.size - needed_bytes, missing_bytes) + tail
