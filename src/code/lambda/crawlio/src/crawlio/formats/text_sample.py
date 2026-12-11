import codecs
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from crawlio.domain.counts import RecordCount
from crawlio.domain.file_format import Compression, InspectionLimits
from crawlio.formats.inspection import InspectionError
from crawlio.ports.byte_source import ByteSource

BYTE_ORDER_MARK = b"\xef\xbb\xbf"
GZIP_WINDOW_BITS = zlib.MAX_WBITS | 16
DISCARD_CHUNK_BYTES = 1_048_576
COMPRESSED_BLOCK_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class TextRegion:
    key: str
    data: bytes
    is_cut: bool

    def decode(self) -> str:
        try:
            if self.is_cut:
                return codecs.getincrementaldecoder("utf-8")().decode(self.data)

            return self.data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise InspectionError(
                f"{self.key} is not valid UTF-8 text: {error.reason}"
            ) from error


@dataclass(frozen=True, slots=True)
class RegionScan:
    header_bytes: int
    record_count: int
    record_bytes: int


type RegionScanner = Callable[[TextRegion], RegionScan]


@dataclass(frozen=True, slots=True)
class TextSample:
    window: TextRegion
    stream: TextRegion
    object_size: int
    byte_order_mark_bytes: int
    is_compressed: bool

    @property
    def is_stream_complete(self) -> bool:
        return not self.stream.is_cut

    @property
    def is_empty(self) -> bool:
        return not self.window.is_cut and not self.window.data

    def record_count(self, scanner: RegionScanner) -> RecordCount:
        if self.is_empty:
            return RecordCount.exact(0)
        if self.is_stream_complete:
            return RecordCount.exact(scanner(self.stream).record_count)
        if self.is_compressed:
            return RecordCount.unknown()

        return self._estimated_count(scanner(self.stream))

    def _estimated_count(self, scan: RegionScan) -> RecordCount:
        if scan.record_count == 0:
            return RecordCount.unknown()
        record_area_bytes = (
            self.object_size - self.byte_order_mark_bytes - scan.header_bytes
        )

        return RecordCount.estimated(
            round(record_area_bytes * scan.record_count / scan.record_bytes)
        )


@dataclass(frozen=True, slots=True)
class StreamBytes:
    text: bytes
    is_complete: bool
    byte_order_mark_bytes: int


def mark_length_of(data: bytes) -> int:
    return len(BYTE_ORDER_MARK) if data.startswith(BYTE_ORDER_MARK) else 0


def may_begin_with_mark(prefix: bytes) -> bool:
    return prefix[: len(BYTE_ORDER_MARK)] == BYTE_ORDER_MARK[: len(prefix)]


class GzipMemberStream:
    def __init__(self, compressed: bytes) -> None:
        self._compressed = compressed
        self._next_block_start = 0
        self._pending = b""
        self._member = zlib.decompressobj(GZIP_WINDOW_BITS)
        self._is_inside_member = False
        self._is_output_waiting = False

    @property
    def is_exhausted(self) -> bool:
        return not self._has_input and not self._is_output_waiting

    @property
    def is_truncated(self) -> bool:
        return self.is_exhausted and self._is_inside_member

    @property
    def _has_input(self) -> bool:
        return bool(self._pending) or self._next_block_start < len(self._compressed)

    def take(self, max_length: int) -> bytes:
        taken = bytearray()
        while not self.is_exhausted and len(taken) < max_length:
            taken += self._decode(max_length - len(taken))

        return bytes(taken)

    def discard_rest(self) -> None:
        while not self.is_exhausted:
            self.take(DISCARD_CHUNK_BYTES)

    def _decode(self, max_length: int) -> bytes:
        decoded = self._member.decompress(self._input_to_feed(), max_length)
        self._is_inside_member = not self._member.eof
        self._is_output_waiting = self._is_inside_member and len(decoded) == max_length
        if self._member.eof:
            self._pending = self._member.unused_data
            self._member = zlib.decompressobj(GZIP_WINDOW_BITS)
        else:
            self._pending = self._member.unconsumed_tail

        return decoded

    def _input_to_feed(self) -> bytes:
        if self._pending:
            return self._pending
        block_start = self._next_block_start
        self._next_block_start += COMPRESSED_BLOCK_BYTES

        return self._compressed[block_start : self._next_block_start]


class GzipDecompressor:
    def __init__(self, key: str, limits: InspectionLimits) -> None:
        self._key = key
        self._head_bytes = limits.text_head_bytes
        self._exact_count_max_bytes = limits.exact_count_max_bytes

    def decompress(self, compressed: bytes, is_whole_object: bool) -> StreamBytes:
        try:
            return self._decompress(compressed, is_whole_object)
        except zlib.error as error:
            raise InspectionError(
                f"{self._key} is not a valid gzip stream: {error}"
            ) from error

    def _decompress(self, compressed: bytes, is_whole_object: bool) -> StreamBytes:
        members = GzipMemberStream(compressed)
        window = members.take(self._window_length)
        output = self._with_confirmed_mark(window, members)
        if is_whole_object:
            members.discard_rest()
            self._require_untruncated(members)
        mark_bytes = mark_length_of(output)

        return StreamBytes(
            output[mark_bytes:],
            is_complete=is_whole_object and self._is_countable(output, mark_bytes),
            byte_order_mark_bytes=mark_bytes,
        )

    @property
    def _window_length(self) -> int:
        return max(self._head_bytes, self._exact_count_max_bytes) + 1

    def _with_confirmed_mark(self, window: bytes, members: GzipMemberStream) -> bytes:
        if not may_begin_with_mark(window):
            return window
        extended = window + members.take(len(BYTE_ORDER_MARK))

        return extended if extended.startswith(BYTE_ORDER_MARK) else window

    def _is_countable(self, output: bytes, mark_bytes: int) -> bool:
        return (
            len(output) <= self._exact_count_max_bytes
            or len(output) - mark_bytes <= self._head_bytes
        )

    def _require_untruncated(self, members: GzipMemberStream) -> None:
        if members.is_truncated:
            raise InspectionError(f"{self._key} is a truncated gzip stream")


class TextSampler:
    def __init__(self, compression: Compression, limits: InspectionLimits) -> None:
        self._compression = compression
        self._limits = limits

    def sample(self, source: ByteSource) -> TextSample:
        stream = self._stream_of(source)
        head_bytes = self._limits.text_head_bytes
        window = TextRegion(
            source.key,
            stream.text[:head_bytes],
            is_cut=not stream.is_complete or len(stream.text) > head_bytes,
        )

        return TextSample(
            window=window,
            stream=TextRegion(source.key, stream.text, is_cut=not stream.is_complete),
            object_size=source.size,
            byte_order_mark_bytes=stream.byte_order_mark_bytes,
            is_compressed=self._compression is Compression.GZIP,
        )

    def _stream_of(self, source: ByteSource) -> StreamBytes:
        if source.size == 0:
            return StreamBytes(b"", is_complete=True, byte_order_mark_bytes=0)
        read_length = self._read_length(source.size)
        if self._compression is Compression.NONE:
            return self._plain_stream(source, read_length)
        decompressor = GzipDecompressor(source.key, self._limits)

        return decompressor.decompress(
            source.read_range(0, read_length),
            is_whole_object=read_length == source.size,
        )

    def _plain_stream(self, source: ByteSource, read_length: int) -> StreamBytes:
        head = source.read_range(0, read_length)
        extended = head + self._follow_up(source, head)
        read_bytes = extended if extended.startswith(BYTE_ORDER_MARK) else head
        mark_bytes = mark_length_of(read_bytes)

        return StreamBytes(
            read_bytes[mark_bytes:],
            is_complete=len(read_bytes) == source.size,
            byte_order_mark_bytes=mark_bytes,
        )

    def _follow_up(self, source: ByteSource, head: bytes) -> bytes:
        follow_up_length = self._follow_up_length(head, source.size)
        if not follow_up_length:
            return b""

        return source.read_range(len(head), follow_up_length)

    def _follow_up_length(self, first_read: bytes, size: int) -> int:
        if not may_begin_with_mark(first_read):
            return 0
        whole_head_end = min(size, len(BYTE_ORDER_MARK) + self._limits.text_head_bytes)

        return max(0, whole_head_end - len(first_read))

    def _read_length(self, size: int) -> int:
        if size <= self._exact_limit:
            return size

        return min(size, self._limits.text_head_bytes)

    @property
    def _exact_limit(self) -> int:
        return self._limits.exact_count_max_bytes
