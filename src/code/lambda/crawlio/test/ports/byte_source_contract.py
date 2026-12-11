import sys
from datetime import UTC, datetime, timedelta, timezone
from typing import Protocol

import pytest
from crawlio.ports.byte_source import ByteSource, InvalidByteRange
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st


class ByteSourceFactory(Protocol):
    def __call__(
        self, key: str, data: bytes, etag: str, *, last_modified: datetime = ...
    ) -> ByteSource: ...


KEY = "lake/orders/part-0.parquet"
CONTENT = b"0123456789"
ETAG = "etag-first"
LAST_MODIFIED = datetime(2024, 5, 1, 12, 0, 0, tzinfo=UTC)
NORMALISED_LAST_MODIFIED = [
    pytest.param(LAST_MODIFIED, LAST_MODIFIED, id="whole-second-utc"),
    pytest.param(
        datetime(2024, 5, 1, 12, 0, 0, 999999, tzinfo=timezone(timedelta(hours=2))),
        datetime(2024, 5, 1, 10, 0, 0, tzinfo=UTC),
        id="fractional-non-utc",
    ),
]
PROPERTY_SETTINGS = settings(
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.differing_executors,
    ]
)

WHOLE_OBJECTS = [
    pytest.param(b"x", id="one-byte"),
    pytest.param(CONTENT, id="ten-bytes"),
    pytest.param(bytes(range(256)) * 4, id="every-byte-value"),
]
VALID_RANGES = [
    pytest.param(0, 10, b"0123456789", id="whole-object"),
    pytest.param(0, 1, b"0", id="first-byte"),
    pytest.param(2, 3, b"234", id="middle"),
    pytest.param(9, 1, b"9", id="last-byte"),
    pytest.param(5, 5, b"56789", id="second-half"),
]
INVALID_RANGES = [
    pytest.param(-1, 1, id="negative-offset"),
    pytest.param(-1, 10, id="negative-offset-ending-inside-the-object"),
    pytest.param(0, 0, id="zero-length-at-the-start"),
    pytest.param(5, 0, id="zero-length-inside-the-object"),
    pytest.param(10, 0, id="zero-length-at-the-end"),
    pytest.param(0, -1, id="negative-length"),
    pytest.param(5, -3, id="negative-length-inside-the-object"),
    pytest.param(5, 6, id="one-byte-past-the-end"),
    pytest.param(9, 2, id="last-byte-plus-one"),
    pytest.param(0, 11, id="whole-object-plus-one-byte"),
    pytest.param(10, 1, id="starting-at-the-end"),
    pytest.param(11, 1, id="starting-past-the-end"),
    pytest.param(0, 2**31, id="length-beyond-32-bits"),
    pytest.param(0, 2**63, id="length-beyond-64-bits"),
    pytest.param(1, sys.maxsize, id="range-end-beyond-64-bits"),
    pytest.param(2**63, 1, id="offset-beyond-64-bits"),
]
RANGES_OF_AN_EMPTY_OBJECT = [
    pytest.param(0, 1, id="first-byte"),
    pytest.param(1, 1, id="second-byte"),
    pytest.param(5, 1, id="far-past-the-end"),
    pytest.param(0, 0, id="zero-length"),
    pytest.param(0, -1, id="negative-length"),
    pytest.param(-1, 1, id="negative-offset"),
    pytest.param(0, 2**63, id="length-beyond-64-bits"),
]


@st.composite
def content_with_valid_range(draw: st.DrawFn) -> tuple[bytes, int, int]:
    content = draw(st.binary(min_size=1, max_size=256))
    offset = draw(st.integers(min_value=0, max_value=len(content) - 1))
    length = draw(st.integers(min_value=1, max_value=len(content) - offset))

    return content, offset, length


@st.composite
def content_with_several_valid_ranges(
    draw: st.DrawFn,
) -> tuple[bytes, list[tuple[int, int]]]:
    content = draw(st.binary(min_size=1, max_size=64))
    offsets = st.integers(min_value=0, max_value=len(content) - 1)
    ranges = draw(
        st.lists(
            offsets.flatmap(
                lambda offset: st.tuples(
                    st.just(offset),
                    st.integers(min_value=1, max_value=len(content) - offset),
                )
            ),
            min_size=2,
            max_size=10,
        )
    )

    return content, ranges


def last_modified_in_utc(source: ByteSource) -> datetime:
    value = source.last_modified
    assert value is not None
    assert value.tzinfo is UTC

    return value


def ranges_past_the_end(size: int) -> st.SearchStrategy[tuple[int, int]]:
    return st.integers(min_value=0, max_value=size + 5).flatmap(
        lambda offset: st.tuples(
            st.just(offset),
            st.integers(min_value=max(size - offset + 1, 1), max_value=size + 200),
        )
    )


@st.composite
def content_with_invalid_range(draw: st.DrawFn) -> tuple[bytes, int, int]:
    content = draw(st.binary(max_size=64))
    offset, length = draw(
        st.one_of(
            st.tuples(
                st.integers(min_value=-100, max_value=-1),
                st.integers(min_value=-100, max_value=200),
            ),
            st.tuples(
                st.integers(min_value=-100, max_value=200),
                st.integers(min_value=-100, max_value=0),
            ),
            ranges_past_the_end(len(content)),
        )
    )

    return content, offset, length


class ByteSourceContract:
    @pytest.fixture
    def byte_source_factory(self) -> ByteSourceFactory:
        raise NotImplementedError

    def test_reports_the_key_size_and_etag_it_was_created_with(
        self, byte_source_factory: ByteSourceFactory
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG)

        assert source.key == KEY
        assert source.size == len(CONTENT)
        assert source.etag == ETAG

    @pytest.mark.parametrize("content", WHOLE_OBJECTS)
    def test_reads_the_whole_object(
        self, byte_source_factory: ByteSourceFactory, content: bytes
    ) -> None:
        source = byte_source_factory(KEY, content, ETAG)

        data = source.read_range(0, source.size)

        assert data == content

    @pytest.mark.parametrize(("offset", "length", "expected"), VALID_RANGES)
    def test_returns_exactly_the_requested_slice(
        self,
        byte_source_factory: ByteSourceFactory,
        offset: int,
        length: int,
        expected: bytes,
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG)

        data = source.read_range(offset, length)

        assert data == expected

    @PROPERTY_SETTINGS
    @given(case=content_with_valid_range())
    def test_any_valid_range_returns_exactly_length_bytes_of_the_object(
        self,
        byte_source_factory: ByteSourceFactory,
        case: tuple[bytes, int, int],
    ) -> None:
        content, offset, length = case
        source = byte_source_factory(KEY, content, ETAG)

        data = source.read_range(offset, length)

        assert isinstance(data, bytes)
        assert len(data) == length
        assert data == content[offset : offset + length]

    @pytest.mark.parametrize(("offset", "length"), INVALID_RANGES)
    def test_rejects_a_range_outside_the_object(
        self, byte_source_factory: ByteSourceFactory, offset: int, length: int
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG)

        with pytest.raises(InvalidByteRange):
            source.read_range(offset, length)

    @PROPERTY_SETTINGS
    @given(case=content_with_invalid_range())
    def test_rejects_any_range_that_is_not_wholly_inside_the_object(
        self,
        byte_source_factory: ByteSourceFactory,
        case: tuple[bytes, int, int],
    ) -> None:
        content, offset, length = case
        source = byte_source_factory(KEY, content, ETAG)

        with pytest.raises(InvalidByteRange):
            source.read_range(offset, length)

    def test_an_empty_object_reports_zero_size_with_its_key_and_etag(
        self, byte_source_factory: ByteSourceFactory
    ) -> None:
        source = byte_source_factory(KEY, b"", ETAG)

        assert source.key == KEY
        assert source.size == 0
        assert source.etag == ETAG

    @pytest.mark.parametrize(("offset", "length"), RANGES_OF_AN_EMPTY_OBJECT)
    def test_rejects_every_range_of_an_empty_object(
        self, byte_source_factory: ByteSourceFactory, offset: int, length: int
    ) -> None:
        source = byte_source_factory(KEY, b"", ETAG)

        with pytest.raises(InvalidByteRange):
            source.read_range(offset, length)

    def test_repeated_reads_return_identical_bytes(
        self, byte_source_factory: ByteSourceFactory
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG)

        first = source.read_range(2, 5)
        source.read_range(0, 10)
        second = source.read_range(2, 5)

        assert first == second == b"23456"

    @PROPERTY_SETTINGS
    @given(case=content_with_valid_range())
    def test_reading_a_valid_range_twice_returns_identical_bytes(
        self,
        byte_source_factory: ByteSourceFactory,
        case: tuple[bytes, int, int],
    ) -> None:
        content, offset, length = case
        source = byte_source_factory(KEY, content, ETAG)

        first = source.read_range(offset, length)
        second = source.read_range(offset, length)

        assert first == second

    def test_last_modified_is_unknown_before_any_read(
        self, byte_source_factory: ByteSourceFactory
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG, last_modified=LAST_MODIFIED)

        assert source.last_modified is None

    @pytest.mark.parametrize(("supplied", "expected"), NORMALISED_LAST_MODIFIED)
    def test_last_modified_after_a_read_is_the_object_value_in_utc(
        self,
        byte_source_factory: ByteSourceFactory,
        supplied: datetime,
        expected: datetime,
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG, last_modified=supplied)

        source.read_range(0, 4)

        assert last_modified_in_utc(source) == expected

    @PROPERTY_SETTINGS
    @given(case=content_with_several_valid_ranges())
    def test_last_modified_is_the_same_after_every_successful_read(
        self,
        byte_source_factory: ByteSourceFactory,
        case: tuple[bytes, list[tuple[int, int]]],
    ) -> None:
        content, ranges = case
        source = byte_source_factory(KEY, content, ETAG, last_modified=LAST_MODIFIED)

        observed: list[datetime | None] = []
        for offset, length in ranges:
            source.read_range(offset, length)
            observed.append(source.last_modified)

        assert observed == [LAST_MODIFIED] * len(ranges)

    @pytest.mark.parametrize(("offset", "length"), INVALID_RANGES)
    def test_last_modified_stays_unknown_after_a_rejected_range_until_a_read_succeeds(
        self, byte_source_factory: ByteSourceFactory, offset: int, length: int
    ) -> None:
        source = byte_source_factory(KEY, CONTENT, ETAG, last_modified=LAST_MODIFIED)

        with pytest.raises(InvalidByteRange):
            source.read_range(offset, length)
        after_rejection = source.last_modified
        source.read_range(0, 1)

        assert after_rejection is None
        assert last_modified_in_utc(source) == LAST_MODIFIED
