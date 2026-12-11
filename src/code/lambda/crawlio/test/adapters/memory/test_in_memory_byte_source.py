from datetime import UTC, datetime

import pytest
from crawlio.adapters.memory.byte_source import (
    UNIX_EPOCH,
    InMemoryByteSource,
    RangeRead,
)
from crawlio.domain.identity import ETAG_GENERATION_PREFIX
from crawlio.ports.byte_source import (
    ByteSource,
    InvalidByteRange,
    ObjectGenerationChanged,
)
from hypothesis import given
from hypothesis import strategies as st

from ...ports.byte_source_contract import (
    ByteSourceContract,
    ByteSourceFactory,
    content_with_valid_range,
    last_modified_in_utc,
)

KEY = "lake/orders/part-0.parquet"
CONTENT = b"0123456789"
ETAG = "etag-first"
REPLACEMENT_ETAG = "etag-second"
FIRST_GENERATION = f"{ETAG_GENERATION_PREFIX}{ETAG}"
FIRST_MODIFIED = datetime(2024, 5, 1, 12, 0, 0, tzinfo=UTC)
LATER_MODIFIED = datetime(2024, 5, 2, 8, 30, 15, tzinfo=UTC)
NAIVE_MODIFIED = datetime(2024, 5, 1, 12, 0, 0)
NORMALISATIONS = [
    pytest.param(
        datetime.fromisoformat("2024-05-01T12:00:00.999999+02:00"),
        datetime(2024, 5, 1, 10, 0, 0, tzinfo=UTC),
        id="positive-offset-truncated-not-rounded",
    ),
    pytest.param(
        datetime.fromisoformat("2024-05-01T23:30:00-05:00"),
        datetime(2024, 5, 2, 4, 30, 0, tzinfo=UTC),
        id="negative-offset-crossing-midnight",
    ),
    pytest.param(
        datetime.fromisoformat("2024-05-01T12:00:00+05:30"),
        datetime(2024, 5, 1, 6, 30, 0, tzinfo=UTC),
        id="half-hour-offset",
    ),
    pytest.param(
        datetime(2024, 5, 1, 12, 0, 0, 999999, tzinfo=UTC),
        datetime(2024, 5, 1, 12, 0, 0, tzinfo=UTC),
        id="utc-with-microseconds-stays-in-the-same-second",
    ),
]


def read_everything(source: ByteSource) -> bytes:
    return source.read_range(0, source.size)


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


@st.composite
def content_with_valid_ranges(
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
            max_size=10,
        )
    )

    return content, ranges


class TestInMemoryByteSource(ByteSourceContract):
    @pytest.fixture
    def byte_source_factory(self) -> ByteSourceFactory:
        return InMemoryByteSource


class TestObservableState:
    def setup_method(self) -> None:
        self.source = InMemoryByteSource(KEY, CONTENT, ETAG)

    @pytest.mark.parametrize(
        ("field_name", "new_value"),
        [
            ("key", "lake/other.parquet"),
            ("size", 99),
            ("etag", REPLACEMENT_ETAG),
            ("reads", ()),
            ("bytes_read", 0),
            ("last_modified", LATER_MODIFIED),
        ],
    )
    def test_observable_state_cannot_be_assigned(
        self, field_name: str, new_value: object
    ) -> None:
        with pytest.raises(AttributeError):
            assign(self.source, field_name, new_value)


class TestReadRecording:
    def setup_method(self) -> None:
        self.source = InMemoryByteSource(KEY, CONTENT, ETAG)

    def test_new_source_has_recorded_nothing(self) -> None:
        assert self.source.reads == ()
        assert self.source.bytes_read == 0

    def test_records_reads_in_call_order(self) -> None:
        self.source.read_range(6, 4)
        self.source.read_range(0, 2)
        self.source.read_range(3, 1)

        assert self.source.reads == (
            RangeRead(6, 4),
            RangeRead(0, 2),
            RangeRead(3, 1),
        )

    def test_records_repeated_reads_each_time(self) -> None:
        self.source.read_range(0, 4)
        self.source.read_range(0, 4)

        assert self.source.reads == (RangeRead(0, 4), RangeRead(0, 4))

    def test_bytes_read_sums_the_recorded_lengths(self) -> None:
        self.source.read_range(6, 4)
        self.source.read_range(0, 2)
        self.source.read_range(0, 2)

        assert self.source.bytes_read == 8

    @given(content_with_valid_range())
    def test_any_valid_range_is_recorded(self, case: tuple[bytes, int, int]) -> None:
        content, offset, length = case
        source = InMemoryByteSource(KEY, content, ETAG)

        source.read_range(offset, length)

        assert source.reads == (RangeRead(offset, length),)
        assert source.bytes_read == length

    def test_rejected_reads_are_not_recorded(self) -> None:
        self.source.read_range(0, 3)

        with pytest.raises(InvalidByteRange):
            self.source.read_range(8, 5)

        assert self.source.reads == (RangeRead(0, 3),)
        assert self.source.bytes_read == 3

    def test_generation_changed_reads_are_not_recorded(self) -> None:
        self.source.read_range(0, 3)
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 3)

        assert self.source.reads == (RangeRead(0, 3),)
        assert self.source.bytes_read == 3

    def test_reads_taken_earlier_do_not_change_when_more_reads_happen(self) -> None:
        self.source.read_range(0, 2)
        snapshot = self.source.reads

        self.source.read_range(4, 3)

        assert snapshot == (RangeRead(0, 2),)
        assert self.source.reads == (RangeRead(0, 2), RangeRead(4, 3))

    @given(content_with_valid_ranges())
    def test_any_sequence_of_valid_reads_is_recorded_in_order(
        self, case: tuple[bytes, list[tuple[int, int]]]
    ) -> None:
        content, ranges = case
        source = InMemoryByteSource(KEY, content, ETAG)

        for offset, length in ranges:
            source.read_range(offset, length)

        assert source.reads == tuple(
            RangeRead(offset, length) for offset, length in ranges
        )
        assert source.bytes_read == sum(length for _, length in ranges)


class TestIndependentSources:
    def test_reads_are_recorded_per_source(self) -> None:
        first = InMemoryByteSource(KEY, CONTENT, ETAG)
        second = InMemoryByteSource(KEY, CONTENT, ETAG)

        first.read_range(0, 4)
        second.read_range(5, 2)

        assert first.reads == (RangeRead(0, 4),)
        assert second.reads == (RangeRead(5, 2),)
        assert first.bytes_read == 4
        assert second.bytes_read == 2

    def test_overwriting_one_source_leaves_the_other_readable(self) -> None:
        first = InMemoryByteSource(KEY, CONTENT, ETAG)
        second = InMemoryByteSource(KEY, CONTENT, ETAG)

        first.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        assert second.read_range(0, 4) == b"0123"
        with pytest.raises(ObjectGenerationChanged):
            first.read_range(0, 4)


class TestObjectOverwrite:
    def setup_method(self) -> None:
        self.source = InMemoryByteSource(KEY, CONTENT, ETAG)

    def test_reads_before_the_overwrite_see_the_first_generation(self) -> None:
        before = self.source.read_range(0, 4)

        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        assert before == b"0123"

    def test_reads_after_the_overwrite_report_the_generation_change(self) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == FIRST_GENERATION

    def test_generation_change_message_names_the_key(self) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert KEY in str(raised.value)

    def test_generation_change_message_names_the_key_and_the_expected_generation(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert str(raised.value) == (
            f"object {KEY} no longer has generation {FIRST_GENERATION}"
        )

    def test_generation_change_carries_no_expected_etag(self) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert not hasattr(raised.value, "expected_etag")

    def test_every_subsequent_read_reports_the_generation_change(self) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        for offset in (0, 3, 9):
            with pytest.raises(ObjectGenerationChanged):
                self.source.read_range(offset, 1)

    def test_identical_bytes_with_a_new_etag_still_change_the_generation(self) -> None:
        self.source.overwrite(CONTENT, REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 4)

    def test_expected_generation_ignores_the_quotes_of_the_etag_it_was_opened_with(
        self,
    ) -> None:
        quoted = InMemoryByteSource(KEY, CONTENT, '"old"')
        quoted.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            quoted.read_range(0, 4)

        assert raised.value.expected_generation == "e:old"

    def test_expected_generation_stays_the_first_seen_one_after_repeated_overwrites(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)
        self.source.overwrite(b"klmnopqrst", "etag-third")

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert raised.value.expected_generation == FIRST_GENERATION

    def test_identity_stays_pinned_to_the_first_generation(self) -> None:
        self.source.overwrite(b"short", REPLACEMENT_ETAG)

        assert self.source.key == KEY
        assert self.source.size == len(CONTENT)
        assert self.source.etag == ETAG

    @pytest.mark.parametrize("replacement", [b"", b"abc", b"0123456789-and-more"])
    def test_replacement_of_any_size_leaves_the_pinned_size_unchanged(
        self, replacement: bytes
    ) -> None:
        self.source.overwrite(replacement, REPLACEMENT_ETAG)
        self.source.overwrite(replacement + replacement, "etag-third")

        assert self.source.size == len(CONTENT)
        assert self.source.etag == ETAG

    @pytest.mark.parametrize("replacement", [b"", b"abc", b"0123456789-and-more"])
    @pytest.mark.parametrize(("offset", "length"), [(0, 10), (0, 1), (2, 3), (9, 1)])
    def test_reads_within_the_first_generation_report_a_change_for_any_replacement(
        self, replacement: bytes, offset: int, length: int
    ) -> None:
        self.source.overwrite(replacement, REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(offset, length)

        assert raised.value.expected_generation == FIRST_GENERATION

    @pytest.mark.parametrize(("offset", "length"), [(0, 4), (6, 4), (10, 1), (0, 19)])
    def test_never_returns_bytes_after_the_object_was_replaced_by_a_larger_one(
        self, offset: int, length: int
    ) -> None:
        self.source.overwrite(b"0123456789-and-more", REPLACEMENT_ETAG)

        with pytest.raises((InvalidByteRange, ObjectGenerationChanged)):
            self.source.read_range(offset, length)


class TestOverwriteIfMatchSemantics:
    def setup_method(self) -> None:
        self.source = InMemoryByteSource(KEY, CONTENT, ETAG)

    def test_overwrite_with_the_original_etag_keeps_reads_working(self) -> None:
        self.source.overwrite(b"abcdefghij", ETAG)

        data = self.source.read_range(0, 4)

        assert data == b"abcd"

    def test_overwrite_with_the_original_etag_and_identical_bytes_keeps_reads_working(
        self,
    ) -> None:
        self.source.overwrite(CONTENT, ETAG)

        data = read_everything(self.source)

        assert data == CONTENT

    def test_reads_after_a_matching_etag_overwrite_are_recorded(self) -> None:
        self.source.read_range(0, 3)
        self.source.overwrite(b"abcdefghij", ETAG)

        self.source.read_range(5, 2)

        assert self.source.reads == (RangeRead(0, 3), RangeRead(5, 2))
        assert self.source.bytes_read == 5

    def test_reads_return_the_latest_bytes_after_repeated_matching_overwrites(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", ETAG)
        self.source.overwrite(b"klmnopqrst", ETAG)

        data = self.source.read_range(2, 5)

        assert data == b"mnopq"

    def test_reads_return_bytes_of_a_larger_replacement_with_the_original_etag(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij-and-more", ETAG)

        data = self.source.read_range(6, 4)

        assert data == b"ghij"

    def test_identity_is_unchanged_by_a_matching_etag_overwrite(self) -> None:
        self.source.overwrite(b"abcdefghij", ETAG)

        assert self.source.key == KEY
        assert self.source.size == len(CONTENT)
        assert self.source.etag == ETAG

    def test_overwrite_with_a_different_etag_reports_the_original_etag(self) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == FIRST_GENERATION

    def test_matching_overwrite_followed_by_a_different_etag_reports_the_change(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", ETAG)
        self.source.overwrite(b"klmnopqrst", REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert raised.value.expected_generation == FIRST_GENERATION

    def test_overwriting_back_to_the_original_etag_makes_reads_succeed_again(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)
        self.source.overwrite(b"klmnopqrst", ETAG)

        data = self.source.read_range(0, 4)

        assert data == b"klmn"

    def test_reads_are_recorded_only_while_the_etag_matches_the_original(
        self,
    ) -> None:
        self.source.read_range(0, 2)
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)
        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 3)
        self.source.overwrite(b"klmnopqrst", ETAG)

        self.source.read_range(0, 4)

        assert self.source.reads == (RangeRead(0, 2), RangeRead(0, 4))
        assert self.source.bytes_read == 6

    def test_a_new_etag_after_restoring_the_original_reports_the_change_again(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)
        self.source.overwrite(b"klmnopqrst", ETAG)
        self.source.overwrite(b"uvwxyzabcd", "etag-third")

        with pytest.raises(ObjectGenerationChanged) as raised:
            self.source.read_range(0, 4)

        assert raised.value.expected_generation == FIRST_GENERATION

    def test_moving_between_other_etags_does_not_restore_reads(self) -> None:
        self.source.overwrite(b"abcdefghij", REPLACEMENT_ETAG)
        self.source.overwrite(b"klmnopqrst", "etag-third")

        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 4)


class TestQuoteInsensitiveGenerations:
    @pytest.mark.parametrize(
        ("opened_with", "overwritten_with"),
        [
            pytest.param('"old"', "old", id="quoted-then-unquoted"),
            pytest.param("old", '"old"', id="unquoted-then-quoted"),
        ],
    )
    def test_respelling_the_same_etag_keeps_reads_working(
        self, opened_with: str, overwritten_with: str
    ) -> None:
        source = InMemoryByteSource(KEY, CONTENT, opened_with)
        source.overwrite(b"abcdefghij", overwritten_with)

        data = source.read_range(0, 4)

        assert data == b"abcd"

    @pytest.mark.parametrize(
        ("opened_with", "overwritten_with"),
        [
            pytest.param("old", "new", id="unquoted"),
            pytest.param('"old"', '"new"', id="quoted"),
        ],
    )
    def test_a_different_etag_reports_the_change_in_either_spelling(
        self, opened_with: str, overwritten_with: str
    ) -> None:
        source = InMemoryByteSource(KEY, CONTENT, opened_with)
        source.overwrite(b"abcdefghij", overwritten_with)

        with pytest.raises(ObjectGenerationChanged) as raised:
            source.read_range(0, 4)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == "e:old"


class TestShorterReplacementWithTheOriginalEtag:
    def setup_method(self) -> None:
        self.source = InMemoryByteSource(KEY, CONTENT, ETAG)

    @pytest.mark.parametrize(
        ("replacement", "offset", "length", "expected"),
        [
            pytest.param(b"abc", 0, 3, b"abc", id="whole-replacement"),
            pytest.param(b"abc", 1, 2, b"bc", id="tail-of-replacement"),
            pytest.param(b"abcdefghi", 0, 9, b"abcdefghi", id="nine-byte-replacement"),
            pytest.param(b"abcdefghi", 8, 1, b"i", id="last-byte-of-replacement"),
        ],
    )
    def test_reads_inside_the_replacement_return_exactly_those_bytes(
        self, replacement: bytes, offset: int, length: int, expected: bytes
    ) -> None:
        self.source.overwrite(replacement, ETAG)

        data = self.source.read_range(offset, length)

        assert data == expected

    @pytest.mark.parametrize(
        ("replacement", "offset", "length"),
        [
            pytest.param(b"", 0, 1, id="empty-replacement-first-byte"),
            pytest.param(b"", 0, 10, id="empty-replacement-whole-object"),
            pytest.param(b"abc", 0, 10, id="three-byte-replacement-whole-object"),
            pytest.param(b"abc", 2, 3, id="range-straddling-the-replacement-end"),
            pytest.param(b"abc", 9, 1, id="range-after-the-replacement-end"),
            pytest.param(b"abcdefghi", 0, 10, id="one-byte-short-whole-object"),
            pytest.param(b"abcdefghi", 9, 1, id="one-byte-short-last-byte"),
        ],
    )
    def test_never_returns_fewer_bytes_than_requested(
        self, replacement: bytes, offset: int, length: int
    ) -> None:
        self.source.overwrite(replacement, ETAG)

        with pytest.raises((InvalidByteRange, ObjectGenerationChanged)):
            self.source.read_range(offset, length)


class TestLastModifiedAcrossOverwrites:
    def setup_method(self) -> None:
        self.source = InMemoryByteSource(
            KEY, CONTENT, ETAG, last_modified=FIRST_MODIFIED
        )

    def test_a_matching_etag_overwrite_after_the_first_read_keeps_the_first_value(
        self,
    ) -> None:
        self.source.read_range(0, 3)

        self.source.overwrite(b"abcdefghij", ETAG, last_modified=LATER_MODIFIED)
        self.source.read_range(0, 3)

        assert last_modified_in_utc(self.source) == FIRST_MODIFIED

    def test_a_matching_etag_overwrite_before_the_first_read_reports_the_new_value(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", ETAG, last_modified=LATER_MODIFIED)

        self.source.read_range(0, 3)

        assert last_modified_in_utc(self.source) == LATER_MODIFIED

    def test_a_different_etag_overwrite_after_a_read_reports_the_change_and_keeps_the_value(
        self,
    ) -> None:
        self.source.read_range(0, 3)
        self.source.overwrite(
            b"abcdefghij", REPLACEMENT_ETAG, last_modified=LATER_MODIFIED
        )

        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 3)

        assert last_modified_in_utc(self.source) == FIRST_MODIFIED

    def test_a_different_etag_overwrite_before_any_read_leaves_the_value_unknown(
        self,
    ) -> None:
        self.source.overwrite(
            b"abcdefghij", REPLACEMENT_ETAG, last_modified=LATER_MODIFIED
        )

        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 3)

        assert self.source.last_modified is None

    def test_a_read_beyond_a_shorter_matching_replacement_leaves_the_value_unknown(
        self,
    ) -> None:
        self.source.overwrite(b"abc", ETAG, last_modified=LATER_MODIFIED)

        with pytest.raises(InvalidByteRange):
            self.source.read_range(0, 10)

        assert self.source.last_modified is None

    def test_an_overwrite_without_last_modified_keeps_the_constructed_value(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", ETAG)

        self.source.read_range(0, 3)

        assert last_modified_in_utc(self.source) == FIRST_MODIFIED

    def test_an_overwrite_without_last_modified_keeps_the_previous_overwrites_value(
        self,
    ) -> None:
        self.source.overwrite(b"abcdefghij", ETAG, last_modified=LATER_MODIFIED)
        self.source.overwrite(b"klmnopqrst", ETAG)

        self.source.read_range(0, 3)

        assert last_modified_in_utc(self.source) == LATER_MODIFIED


class TestLastModifiedValidation:
    def test_a_naive_value_is_rejected_naming_the_key_and_the_value(self) -> None:
        with pytest.raises(ValueError) as raised:
            InMemoryByteSource(KEY, CONTENT, ETAG, last_modified=NAIVE_MODIFIED)

        assert KEY in str(raised.value)
        assert NAIVE_MODIFIED.isoformat() in str(raised.value)

    def test_a_naive_overwrite_value_is_rejected_naming_the_key_and_the_value(
        self,
    ) -> None:
        source = InMemoryByteSource(KEY, CONTENT, ETAG)

        with pytest.raises(ValueError) as raised:
            source.overwrite(b"abcdefghij", ETAG, last_modified=NAIVE_MODIFIED)

        assert KEY in str(raised.value)
        assert NAIVE_MODIFIED.isoformat() in str(raised.value)


class TestLastModifiedNormalisation:
    @pytest.mark.parametrize(("supplied", "expected"), NORMALISATIONS)
    def test_a_constructed_value_is_reported_in_utc_truncated_to_the_second(
        self, supplied: datetime, expected: datetime
    ) -> None:
        source = InMemoryByteSource(KEY, CONTENT, ETAG, last_modified=supplied)

        source.read_range(0, 3)

        assert last_modified_in_utc(source) == expected

    @pytest.mark.parametrize(("supplied", "expected"), NORMALISATIONS)
    def test_an_overwrite_value_is_reported_in_utc_truncated_to_the_second(
        self, supplied: datetime, expected: datetime
    ) -> None:
        source = InMemoryByteSource(KEY, CONTENT, ETAG)
        source.overwrite(b"abcdefghij", ETAG, last_modified=supplied)

        source.read_range(0, 3)

        assert last_modified_in_utc(source) == expected

    def test_the_value_defaults_to_the_unix_epoch(self) -> None:
        source = InMemoryByteSource(KEY, CONTENT, ETAG)

        source.read_range(0, 3)

        assert last_modified_in_utc(source) == UNIX_EPOCH
        assert UNIX_EPOCH.timestamp() == 0
