from dataclasses import FrozenInstanceError

import pytest
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    FileFormat,
    FileFormatError,
    InspectionLimits,
    JsonFormat,
    ParquetFormat,
)
from hypothesis import given
from hypothesis import strategies as st

delimiter_characters = st.characters(exclude_characters="\r\n")


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def describe(file_format: FileFormat) -> str:
    match file_format:
        case ParquetFormat():
            return "parquet"
        case CsvFormat():
            return "csv"
        case JsonFormat():
            return "json"


class TestFileFormatKinds:
    @pytest.mark.parametrize(
        ("file_format", "label"),
        [
            (ParquetFormat(), "parquet"),
            (CsvFormat(), "csv"),
            (JsonFormat(), "json"),
        ],
    )
    def test_each_kind_is_a_file_format(
        self, file_format: FileFormat, label: str
    ) -> None:
        assert describe(file_format) == label

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            (ParquetFormat(), JsonFormat()),
            (JsonFormat(), CsvFormat()),
            (CsvFormat(), ParquetFormat()),
        ],
    )
    def test_formats_of_different_kinds_are_never_equal(
        self, left: FileFormat, right: FileFormat
    ) -> None:
        assert left != right


class TestCsvFormat:
    def test_defaults_to_comma_separated_with_one_header_line(self) -> None:
        csv_format = CsvFormat()

        assert csv_format.delimiter == ","
        assert csv_format.header_lines == 1
        assert csv_format.quote_char is None
        assert csv_format.compression is Compression.NONE
        assert csv_format.has_header

    @pytest.mark.parametrize("delimiter", ["\t", "|", ";"])
    def test_accepts_common_delimiters(self, delimiter: str) -> None:
        assert CsvFormat(delimiter=delimiter).delimiter == delimiter

    @given(delimiter_characters)
    def test_accepts_any_single_character_delimiter_except_line_breaks(
        self, delimiter: str
    ) -> None:
        assert CsvFormat(delimiter=delimiter).delimiter == delimiter

    @pytest.mark.parametrize(("header_lines", "expected"), [(0, False), (1, True)])
    def test_has_header_follows_header_lines(
        self, header_lines: int, expected: bool
    ) -> None:
        assert CsvFormat(header_lines=header_lines).has_header is expected

    @pytest.mark.parametrize("delimiter", [" ", "§", "\U0001f600"])
    def test_accepts_space_and_non_ascii_single_character_delimiters(
        self, delimiter: str
    ) -> None:
        assert CsvFormat(delimiter=delimiter).delimiter == delimiter

    @pytest.mark.parametrize("quote_char", ['"', "'"])
    def test_accepts_quote_character(self, quote_char: str) -> None:
        assert CsvFormat(quote_char=quote_char).quote_char == quote_char

    def test_accepts_single_quote_with_tab_delimiter(self) -> None:
        csv_format = CsvFormat(delimiter="\t", quote_char="'")

        assert csv_format.delimiter == "\t"
        assert csv_format.quote_char == "'"

    def test_accepts_quote_character_with_custom_delimiter(self) -> None:
        csv_format = CsvFormat(delimiter="|", quote_char='"')

        assert csv_format.delimiter == "|"
        assert csv_format.quote_char == '"'

    def test_keeps_gzip_compression(self) -> None:
        assert CsvFormat(compression=Compression.GZIP).compression is Compression.GZIP

    @pytest.mark.parametrize("delimiter", ["", ",,", "\r\n", "\n", "\r"])
    def test_rejects_invalid_delimiters(self, delimiter: str) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(delimiter=delimiter)

    @pytest.mark.parametrize("delimiter", ["ab", "\t\t", "e\u0301", "a\n", "\n\n"])
    def test_rejects_multi_character_delimiters(self, delimiter: str) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(delimiter=delimiter)

    @pytest.mark.parametrize("quote_char", ["", "''", '""', "\n", "\r", "\r\n"])
    def test_rejects_invalid_quote_characters(self, quote_char: str) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(quote_char=quote_char)

    @pytest.mark.parametrize("quote_char", ["'\"", "e\u0301", "a\n"])
    def test_rejects_multi_character_quote_characters(self, quote_char: str) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(delimiter="|", quote_char=quote_char)

    @pytest.mark.parametrize(
        ("delimiter", "quote_char"), [("|", "|"), (",", ","), ("\t", "\t")]
    )
    def test_rejects_quote_character_equal_to_delimiter(
        self, delimiter: str, quote_char: str
    ) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(delimiter=delimiter, quote_char=quote_char)

    @given(delimiter_characters)
    def test_rejects_quote_character_equal_to_any_delimiter(
        self, character: str
    ) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(delimiter=character, quote_char=character)

    @pytest.mark.parametrize("header_lines", [-1, 2, 10])
    def test_rejects_header_line_counts_other_than_zero_or_one(
        self, header_lines: int
    ) -> None:
        with pytest.raises(FileFormatError):
            CsvFormat(header_lines=header_lines)

    @pytest.mark.parametrize(
        "delimiter",
        [
            pytest.param("\u0000", id="nul"),
            pytest.param("\x0b", id="vertical-tab"),
            pytest.param("\x0c", id="form-feed"),
            pytest.param("\x1c", id="file-separator"),
            pytest.param("\x85", id="next-line"),
            pytest.param("\u2028", id="line-separator"),
            pytest.param("\u2029", id="paragraph-separator"),
        ],
    )
    def test_accepts_control_and_unicode_line_separator_characters_as_delimiters(
        self, delimiter: str
    ) -> None:
        assert CsvFormat(delimiter=delimiter).delimiter == delimiter

    @pytest.mark.parametrize(
        "quote_char",
        [
            pytest.param("\u0000", id="nul"),
            pytest.param("\x0b", id="vertical-tab"),
            pytest.param("\x1c", id="file-separator"),
            pytest.param("\x85", id="next-line"),
            pytest.param("\u2028", id="line-separator"),
        ],
    )
    def test_accepts_control_and_unicode_line_separator_characters_as_quotes(
        self, quote_char: str
    ) -> None:
        assert CsvFormat(quote_char=quote_char).quote_char == quote_char

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("\U0001f468\u200d\U0001f469", id="zero-width-joined-emoji"),
            pytest.param("\U0001f1fa\U0001f1f8", id="regional-indicator-flag"),
            pytest.param("\u0000\u0000", id="two-nuls"),
        ],
    )
    def test_rejects_multi_codepoint_delimiters_and_quote_characters(
        self, text: str
    ) -> None:
        with pytest.raises(FileFormatError, match="delimiter"):
            CsvFormat(delimiter=text)
        with pytest.raises(FileFormatError, match="quote character"):
            CsvFormat(delimiter="|", quote_char=text)

    def test_rejects_a_quote_character_equal_to_the_default_delimiter(self) -> None:
        with pytest.raises(FileFormatError, match="differ from the delimiter"):
            CsvFormat(quote_char=",")

    @pytest.mark.parametrize("header_lines", [-1, 2])
    def test_names_the_header_lines_in_the_rejection(self, header_lines: int) -> None:
        with pytest.raises(FileFormatError, match="header lines"):
            CsvFormat(header_lines=header_lines)

    @pytest.mark.parametrize("flag", [True, False])
    def test_rejects_a_boolean_as_the_header_line_count(self, flag: bool) -> None:
        with pytest.raises(FileFormatError, match="header lines"):
            CsvFormat(header_lines=flag)

    def test_equal_when_all_fields_match(self) -> None:
        assert CsvFormat() == CsvFormat(",", 1, None, Compression.NONE)

    @pytest.mark.parametrize(
        "other",
        [
            CsvFormat(delimiter="|"),
            CsvFormat(header_lines=0),
            CsvFormat(quote_char='"'),
            CsvFormat(compression=Compression.GZIP),
        ],
    )
    def test_differs_when_any_field_differs(self, other: CsvFormat) -> None:
        assert CsvFormat() != other


class TestJsonFormat:
    def test_keeps_gzip_compression(self) -> None:
        assert JsonFormat(compression=Compression.GZIP).compression is Compression.GZIP

    def test_differs_by_compression(self) -> None:
        assert JsonFormat() != JsonFormat(compression=Compression.GZIP)


class TestFileFormatHashing:
    def test_equal_formats_collapse_in_a_set(self) -> None:
        formats: set[FileFormat] = {
            ParquetFormat(),
            ParquetFormat(),
            CsvFormat(),
            CsvFormat(",", 1, None, Compression.NONE),
            JsonFormat(),
            JsonFormat(Compression.NONE),
        }

        assert formats == {ParquetFormat(), CsvFormat(), JsonFormat()}

    def test_formats_differing_in_any_field_stay_distinct_in_a_set(self) -> None:
        formats: set[FileFormat] = {
            CsvFormat(),
            CsvFormat(delimiter="|"),
            CsvFormat(header_lines=0),
            CsvFormat(quote_char='"'),
            CsvFormat(compression=Compression.GZIP),
            JsonFormat(),
            JsonFormat(compression=Compression.GZIP),
        }

        assert len(formats) == 7

    def test_can_key_a_mapping_by_format(self) -> None:
        extensions: dict[FileFormat, str] = {
            ParquetFormat(): ".parquet",
            CsvFormat(compression=Compression.GZIP): ".csv.gz",
        }

        assert extensions[ParquetFormat()] == ".parquet"
        assert extensions[CsvFormat(compression=Compression.GZIP)] == ".csv.gz"
        assert CsvFormat() not in extensions

    def test_parameterless_formats_of_the_same_kind_are_equal(self) -> None:
        assert ParquetFormat() == ParquetFormat()
        assert JsonFormat() == JsonFormat(Compression.NONE)


class TestInspectionLimits:
    def test_defaults_to_64_kib_windows_and_8_mib_exact_count_budget(self) -> None:
        limits = InspectionLimits()

        assert limits.parquet_tail_bytes == 65536
        assert limits.text_head_bytes == 65536
        assert limits.exact_count_max_bytes == 8388608

    def test_keeps_custom_limits(self) -> None:
        limits = InspectionLimits(
            parquet_tail_bytes=1024, text_head_bytes=2048, exact_count_max_bytes=4096
        )

        assert limits.parquet_tail_bytes == 1024
        assert limits.text_head_bytes == 2048
        assert limits.exact_count_max_bytes == 4096

    def test_accepts_parquet_tail_of_exactly_the_trailer_size(self) -> None:
        assert InspectionLimits(parquet_tail_bytes=8).parquet_tail_bytes == 8

    def test_accepts_the_smallest_text_head_and_exact_count_budget(self) -> None:
        limits = InspectionLimits(text_head_bytes=1, exact_count_max_bytes=1)

        assert limits.text_head_bytes == 1
        assert limits.exact_count_max_bytes == 1

    def test_equal_when_all_limits_match(self) -> None:
        assert InspectionLimits() == InspectionLimits(65536, 65536, 8388608)
        assert hash(InspectionLimits()) == hash(InspectionLimits(65536, 65536, 8388608))

    @pytest.mark.parametrize(
        "other",
        [
            InspectionLimits(parquet_tail_bytes=1024),
            InspectionLimits(text_head_bytes=1024),
            InspectionLimits(exact_count_max_bytes=1024),
        ],
    )
    def test_differs_when_any_limit_differs(self, other: InspectionLimits) -> None:
        assert InspectionLimits() != other
        assert len({InspectionLimits(), other}) == 2

    @pytest.mark.parametrize("parquet_tail_bytes", [-1, 0, 7])
    def test_rejects_parquet_tail_smaller_than_the_trailer(
        self, parquet_tail_bytes: int
    ) -> None:
        with pytest.raises(FileFormatError):
            InspectionLimits(parquet_tail_bytes=parquet_tail_bytes)

    @pytest.mark.parametrize("text_head_bytes", [-1, 0])
    def test_rejects_non_positive_text_head(self, text_head_bytes: int) -> None:
        with pytest.raises(FileFormatError):
            InspectionLimits(text_head_bytes=text_head_bytes)

    @pytest.mark.parametrize("exact_count_max_bytes", [-1024, -1, 0])
    def test_rejects_an_exact_count_budget_below_one(
        self, exact_count_max_bytes: int
    ) -> None:
        with pytest.raises(FileFormatError):
            InspectionLimits(exact_count_max_bytes=exact_count_max_bytes)

    @given(st.integers(max_value=0))
    def test_rejects_any_exact_count_budget_below_one(
        self, exact_count_max_bytes: int
    ) -> None:
        with pytest.raises(FileFormatError):
            InspectionLimits(exact_count_max_bytes=exact_count_max_bytes)

    @pytest.mark.parametrize(
        ("limits_fields", "field_name"),
        [
            pytest.param({"parquet_tail_bytes": 7}, "parquet tail", id="parquet-tail"),
            pytest.param({"text_head_bytes": 0}, "text head bytes", id="text-head"),
            pytest.param(
                {"exact_count_max_bytes": 0}, "exact count max bytes", id="exact-count"
            ),
        ],
    )
    def test_names_the_offending_limit_in_the_rejection(
        self, limits_fields: dict[str, int], field_name: str
    ) -> None:
        with pytest.raises(FileFormatError, match=field_name):
            InspectionLimits(**limits_fields)

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize(
        ("field_name", "limit_label"),
        [
            pytest.param("parquet_tail_bytes", "parquet tail", id="parquet-tail"),
            pytest.param("text_head_bytes", "text head bytes", id="text-head"),
            pytest.param(
                "exact_count_max_bytes", "exact count max bytes", id="exact-count"
            ),
        ],
    )
    def test_rejects_a_boolean_for_every_limit(
        self, field_name: str, limit_label: str, flag: bool
    ) -> None:
        with pytest.raises(FileFormatError, match=limit_label):
            InspectionLimits(**{field_name: flag})

    def test_accepts_every_limit_at_its_minimum(self) -> None:
        limits = InspectionLimits(
            parquet_tail_bytes=8, text_head_bytes=1, exact_count_max_bytes=1
        )

        assert limits.parquet_tail_bytes == 8
        assert limits.text_head_bytes == 1
        assert limits.exact_count_max_bytes == 1

    @given(
        st.integers(min_value=8),
        st.integers(min_value=1),
        st.integers(min_value=1),
    )
    def test_accepts_any_limits_within_bounds(
        self, parquet_tail_bytes: int, text_head_bytes: int, exact_count_max_bytes: int
    ) -> None:
        limits = InspectionLimits(
            parquet_tail_bytes, text_head_bytes, exact_count_max_bytes
        )

        assert limits.parquet_tail_bytes == parquet_tail_bytes
        assert limits.text_head_bytes == text_head_bytes
        assert limits.exact_count_max_bytes == exact_count_max_bytes


class TestValueObjectImmutability:
    @pytest.mark.parametrize(
        ("value_object", "field_name", "new_value"),
        [
            (CsvFormat(), "delimiter", "|"),
            (CsvFormat(), "header_lines", 0),
            (CsvFormat(), "quote_char", '"'),
            (CsvFormat(), "compression", Compression.GZIP),
            (JsonFormat(), "compression", Compression.GZIP),
            (InspectionLimits(), "parquet_tail_bytes", 1024),
            (InspectionLimits(), "text_head_bytes", 1024),
            (InspectionLimits(), "exact_count_max_bytes", 1024),
        ],
    )
    def test_fields_cannot_be_assigned(
        self, value_object: object, field_name: str, new_value: object
    ) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(value_object, field_name, new_value)
