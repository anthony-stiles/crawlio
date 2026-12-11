from copy import replace
from dataclasses import FrozenInstanceError
from itertools import permutations

import pytest
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    FileFormat,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.hive_types import HiveTypeParser
from crawlio.domain.reader_compatibility import (
    CompatibilityVerdict,
    Reader,
    ReaderCompatibility,
    ReaderSet,
    ReaderSetError,
)
from hypothesis import given
from hypothesis import strategies as st

PARQUET = ParquetFormat()
CSV = CsvFormat()
JSON = JsonFormat()
TEXT_FORMATS = [pytest.param(CSV, id="csv"), pytest.param(JSON, id="json")]
ALL_FORMATS = [pytest.param(PARQUET, id="parquet"), *TEXT_FORMATS]

NAMED_READERS = (Reader.ATHENA_V3, Reader.SPARK_3_5, Reader.SPARK_4, Reader.HIVE_3)
NAMED_READER_NAMES = tuple(reader.value for reader in NAMED_READERS)
READER_NAMES = frozenset(reader.value for reader in Reader)
KNOWN_READER_NAMES = "unknown, athena-v3, spark-3.5, spark-4, hive-3"
NON_READER_MEMBERS = [
    pytest.param("bogus", id="unrecognised-text"),
    pytest.param("athena-v3", id="text-equal-to-a-reader-value"),
    pytest.param(b"spark-4", id="bytes"),
    pytest.param(42, id="integer"),
    pytest.param(None, id="none"),
]
UNKNOWN_NAMES = [
    pytest.param("Athena-V3", id="different-case"),
    pytest.param("UNKNOWN", id="unknown-in-capitals"),
    pytest.param(" spark-4", id="leading-space"),
    pytest.param("spark-4 ", id="trailing-space"),
    pytest.param("ATHENA_V3", id="member-name-instead-of-value"),
    pytest.param("spark-3", id="missing-minor-version"),
    pytest.param("", id="empty-text"),
]
SAFE = True
UNSAFE = False
VERIFY = False

SMALL_INTEGER_WIDENINGS = [
    ("tinyint", "smallint"),
    ("smallint", "int"),
    ("tinyint", "int"),
]
INTEGER_TO_BIGINT = [("tinyint", "bigint"), ("smallint", "bigint"), ("int", "bigint")]
FLOAT_TO_DOUBLE = [("float", "double")]
DECIMAL_WIDENINGS = [
    ("decimal(10,2)", "decimal(12,2)"),
    ("decimal(10,2)", "decimal(12,4)"),
]
VARCHAR_WIDENINGS = [("varchar(10)", "varchar(20)"), ("varchar(10)", "string")]
CHAR_CONVERSIONS = [
    ("char(3)", "string"),
    ("char(3)", "char(5)"),
    ("char(3)", "varchar(10)"),
    ("char(3)", "bigint"),
]

PARQUET_MATRIX = [
    (SMALL_INTEGER_WIDENINGS, (SAFE, SAFE, SAFE, SAFE)),
    (INTEGER_TO_BIGINT, (SAFE, UNSAFE, SAFE, VERIFY)),
    (FLOAT_TO_DOUBLE, (SAFE, UNSAFE, SAFE, VERIFY)),
    (DECIMAL_WIDENINGS, (VERIFY, UNSAFE, SAFE, VERIFY)),
    (VARCHAR_WIDENINGS, (SAFE, SAFE, SAFE, SAFE)),
    (CHAR_CONVERSIONS, (UNSAFE, UNSAFE, UNSAFE, UNSAFE)),
]
TEXT_MATRIX = [
    (SMALL_INTEGER_WIDENINGS, SAFE),
    (INTEGER_TO_BIGINT, SAFE),
    (FLOAT_TO_DOUBLE, SAFE),
    (DECIMAL_WIDENINGS, SAFE),
    (VARCHAR_WIDENINGS, SAFE),
    (CHAR_CONVERSIONS, UNSAFE),
]
PARQUET_CASES = [
    pytest.param(
        file_type,
        table_type,
        reader,
        expected,
        id=f"{file_type}->{table_type}:{reader.value}",
    )
    for pairs, expectations in PARQUET_MATRIX
    for file_type, table_type in pairs
    for reader, expected in zip(NAMED_READERS, expectations, strict=True)
]
TEXT_CASES = [
    pytest.param(file_type, table_type, expected, id=f"{file_type}->{table_type}")
    for pairs, expected in TEXT_MATRIX
    for file_type, table_type in pairs
]
UNKNOWN_READER_UNSAFE_PAIRS = [
    ("tinyint", "bigint"),
    ("int", "bigint"),
    ("float", "double"),
    ("decimal(10,2)", "decimal(12,2)"),
    ("varchar(10)", "varchar(20)"),
    ("varchar(10)", "string"),
    ("char(3)", "string"),
]
PAIRS_OUTSIDE_THE_MATRIX = [
    ("bigint", "int"),
    ("smallint", "tinyint"),
    ("string", "varchar(10)"),
    ("varchar(20)", "varchar(10)"),
    ("decimal(10,2)", "decimal(10,4)"),
    ("decimal(12,2)", "decimal(10,2)"),
    ("int", "string"),
    ("double", "float"),
    ("array<int>", "array<bigint>"),
    ("map<string,int>", "map<string,bigint>"),
    ("struct<a:int>", "struct<a:bigint>"),
]
PARSER = HiveTypeParser()
FORMATS_BY_NAME = [(PARQUET, "parquet"), (CSV, "csv"), (JSON, "json")]
CONFIGURED_TEXT_FORMATS = [
    pytest.param(
        CsvFormat(delimiter="|", header_lines=0, compression=Compression.GZIP),
        "csv",
        id="csv-headerless-gzip",
    ),
    pytest.param(CsvFormat(quote_char='"'), "csv", id="csv-quoted"),
    pytest.param(JsonFormat(compression=Compression.GZIP), "json", id="json-gzip"),
]
READER_SETS = [
    pytest.param(ReaderSet.unknown(), id="unknown"),
    *(pytest.param(ReaderSet((reader,)), id=reader.value) for reader in NAMED_READERS),
    pytest.param(ReaderSet(NAMED_READERS), id="every-named-reader"),
]
IDENTICAL_TYPES = [
    "tinyint",
    "int",
    "bigint",
    "float",
    "double",
    "string",
    "varchar(10)",
    "decimal(10,2)",
]
WIDER_DECIMALS = [
    pytest.param("decimal(10,2)", "decimal(12,2)", id="same-scale-wider-precision"),
    pytest.param(
        "decimal(10,2)", "decimal(11,3)", id="scale-up-with-same-integral-digits"
    ),
    pytest.param("decimal(10,2)", "decimal(38,2)", id="maximum-precision"),
    pytest.param("decimal(10,2)", "decimal(38,10)", id="scale-and-integral-digits-up"),
    pytest.param("decimal(10,0)", "decimal(11,0)", id="integers"),
    pytest.param("decimal(5,5)", "decimal(6,6)", id="no-integral-digits"),
]
NOT_WIDER_DECIMALS = [
    pytest.param("decimal(10,2)", "decimal(10,2)", id="identical"),
    pytest.param("decimal(10,4)", "decimal(12,2)", id="scale-down-precision-up"),
    pytest.param("decimal(10,2)", "decimal(10,3)", id="scale-up-loses-integral-digit"),
    pytest.param("decimal(12,2)", "decimal(10,2)", id="same-scale-narrower-precision"),
    pytest.param("decimal(10,2)", "decimal(9,1)", id="both-shrink"),
    pytest.param("decimal(10,2)", "decimal(8,0)", id="scale-down-same-integral-digits"),
]
UNRELATED_PAIRS = [
    ("int", "double"),
    ("int", "float"),
    ("bigint", "double"),
    ("float", "decimal(10,2)"),
    ("decimal(10,2)", "double"),
    ("decimal(10,2)", "bigint"),
    ("bigint", "decimal(20,0)"),
    ("smallint", "string"),
    ("string", "char(10)"),
    ("varchar(10)", "char(10)"),
    ("boolean", "int"),
    ("date", "timestamp"),
    ("timestamp", "date"),
    ("binary", "string"),
    ("array<int>", "int"),
    ("int", "array<int>"),
    ("struct<a:int>", "struct<a:int,b:int>"),
    ("map<string,int>", "array<int>"),
]
SWEPT_TYPES = [
    "tinyint",
    "smallint",
    "int",
    "bigint",
    "float",
    "double",
    "string",
    "boolean",
    "varchar(10)",
    "varchar(20)",
    "char(3)",
    "char(10)",
    "decimal(10,2)",
    "decimal(12,2)",
    "decimal(12,4)",
    "decimal(10,4)",
    "decimal(38,10)",
    "array<int>",
    "array<bigint>",
    "map<string,int>",
    "struct<a:int>",
]
format_choices = st.sampled_from(FORMATS_BY_NAME)
type_choices = st.sampled_from(SWEPT_TYPES)
reader_lists = st.lists(st.sampled_from(NAMED_READERS), min_size=1, unique=True)
reader_name_lists = st.lists(
    st.sampled_from(NAMED_READER_NAMES), min_size=1, unique=True
)
unlisted_names = st.text().filter(lambda text: text not in READER_NAMES)


def single(reader: Reader) -> ReaderSet:
    return ReaderSet((reader,))


def readers_listing(*members: object) -> ReaderSet:
    return replace(ReaderSet.unknown(), readers=members)


def verdict_for(
    storage: FileFormat, file_type: str, table_type: str, readers: ReaderSet
) -> CompatibilityVerdict:
    return ReaderCompatibility().verdict(
        storage, PARSER.parse(file_type), PARSER.parse(table_type), readers
    )


class TestReader:
    def test_names_each_supported_reader(self) -> None:
        assert {reader.name: reader.value for reader in Reader} == {
            "UNKNOWN": "unknown",
            "ATHENA_V3": "athena-v3",
            "SPARK_3_5": "spark-3.5",
            "SPARK_4": "spark-4",
            "HIVE_3": "hive-3",
        }


class TestReaderSet:
    def test_rejects_an_empty_set(self) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet(())

    @pytest.mark.parametrize(
        "readers",
        [
            pytest.param((Reader.SPARK_4, Reader.SPARK_4), id="named-twice"),
            pytest.param(
                (Reader.ATHENA_V3, Reader.SPARK_4, Reader.ATHENA_V3),
                id="named-twice-among-others",
            ),
            pytest.param((Reader.UNKNOWN, Reader.UNKNOWN), id="unknown-twice"),
        ],
    )
    def test_rejects_duplicate_readers(self, readers: tuple[Reader, ...]) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet(readers)

    @pytest.mark.parametrize(
        "readers",
        [
            pytest.param((Reader.UNKNOWN, Reader.SPARK_4), id="unknown-first"),
            pytest.param((Reader.SPARK_4, Reader.UNKNOWN), id="unknown-last"),
            pytest.param(
                (Reader.ATHENA_V3, Reader.UNKNOWN, Reader.HIVE_3), id="unknown-between"
            ),
        ],
    )
    def test_rejects_unknown_combined_with_named_readers(
        self, readers: tuple[Reader, ...]
    ) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet(readers)

    def test_reader_set_error_is_a_value_error(self) -> None:
        assert issubclass(ReaderSetError, ValueError)

    @pytest.mark.parametrize("order", list(permutations(NAMED_READERS)))
    def test_sets_listing_the_same_readers_in_any_order_are_the_same_set(
        self, order: tuple[Reader, ...]
    ) -> None:
        declared = ReaderSet(NAMED_READERS)

        shuffled = ReaderSet(order)

        assert shuffled == declared
        assert hash(shuffled) == hash(declared)
        assert shuffled.readers == NAMED_READERS

    def test_sets_with_different_readers_are_different(self) -> None:
        athena = single(Reader.ATHENA_V3)
        spark = single(Reader.SPARK_4)

        assert athena != spark
        assert len({athena, spark, ReaderSet.unknown()}) == 3

    def test_unknown_set_holds_only_the_unknown_reader(self) -> None:
        readers = ReaderSet.unknown()

        assert readers.readers == (Reader.UNKNOWN,)
        assert readers == single(Reader.UNKNOWN)
        assert readers.is_unknown

    @pytest.mark.parametrize(
        "readers",
        [
            pytest.param(single(Reader.SPARK_4), id="one-named-reader"),
            pytest.param(ReaderSet(NAMED_READERS), id="every-named-reader"),
        ],
    )
    def test_named_sets_are_not_unknown(self, readers: ReaderSet) -> None:
        assert not readers.is_unknown

    def test_iterates_over_its_readers(self) -> None:
        readers = ReaderSet((Reader.HIVE_3, Reader.SPARK_3_5))

        assert list(readers) == [Reader.SPARK_3_5, Reader.HIVE_3]

    def test_attributes_cannot_be_reassigned(self) -> None:
        readers = ReaderSet.unknown()
        attribute = "readers"

        with pytest.raises(FrozenInstanceError):
            setattr(readers, attribute, (Reader.SPARK_4,))


class TestReaderSetRejectsMembersThatAreNotReaders:
    @pytest.mark.parametrize("member", NON_READER_MEMBERS)
    def test_rejects_a_member_that_is_not_a_reader(self, member: object) -> None:
        with pytest.raises(ReaderSetError):
            readers_listing(member)

    @pytest.mark.parametrize("member", NON_READER_MEMBERS)
    def test_rejects_a_non_reader_listed_among_readers(self, member: object) -> None:
        with pytest.raises(ReaderSetError):
            readers_listing(Reader.SPARK_4, member, Reader.HIVE_3)

    @pytest.mark.parametrize("member", NON_READER_MEMBERS)
    def test_names_the_offending_member(self, member: object) -> None:
        with pytest.raises(ReaderSetError) as raised:
            readers_listing(Reader.SPARK_4, member)

        assert repr(member) in str(raised.value)

    def test_names_every_offending_member(self) -> None:
        with pytest.raises(ReaderSetError) as raised:
            readers_listing("bogus", Reader.SPARK_4, 42)

        assert "'bogus'" in str(raised.value)
        assert "42" in str(raised.value)

    @pytest.mark.parametrize("member", NON_READER_MEMBERS)
    def test_lists_the_known_reader_names(self, member: object) -> None:
        with pytest.raises(ReaderSetError) as raised:
            readers_listing(member)

        assert KNOWN_READER_NAMES in str(raised.value)

    def test_rejects_the_unknown_value_given_as_text(self) -> None:
        with pytest.raises(ReaderSetError) as raised:
            readers_listing("unknown")

        assert "'unknown'" in str(raised.value)

    def test_still_accepts_readers_given_as_enum_members(self) -> None:
        readers = readers_listing(Reader.HIVE_3, Reader.SPARK_4)

        assert readers == ReaderSet((Reader.SPARK_4, Reader.HIVE_3))

    @pytest.mark.parametrize(
        ("members", "offender"),
        [
            pytest.param(
                ("spark-4", Reader.SPARK_4),
                "spark-4",
                id="text-equal-to-a-listed-reader",
            ),
            pytest.param(("bogus", "bogus"), "bogus", id="same-non-reader-twice"),
            pytest.param(
                (Reader.SPARK_4, Reader.SPARK_4, 42),
                42,
                id="duplicate-readers-and-a-non-reader",
            ),
            pytest.param(
                (Reader.UNKNOWN, "bogus"), "bogus", id="unknown-and-a-text-non-reader"
            ),
            pytest.param(
                (Reader.UNKNOWN, 42), 42, id="unknown-and-an-integer-non-reader"
            ),
        ],
    )
    def test_reports_the_non_reader_before_any_other_problem(
        self, members: tuple[object, ...], offender: object
    ) -> None:
        with pytest.raises(ReaderSetError) as raised:
            readers_listing(*members)

        message = str(raised.value)
        assert repr(offender) in message
        assert "duplicate" not in message
        assert "combined" not in message

    def test_does_not_blame_the_readers_listed_correctly(self) -> None:
        with pytest.raises(ReaderSetError) as raised:
            readers_listing(Reader.ATHENA_V3, "bogus")

        message = str(raised.value).replace(KNOWN_READER_NAMES, "")
        assert "bogus" in message
        assert "athena-v3" not in message
        assert "ATHENA_V3" not in message


class TestReaderSetFromNames:
    def test_maps_the_unknown_name_to_the_unknown_set(self) -> None:
        assert ReaderSet.from_names(["unknown"]) == ReaderSet.unknown()

    @pytest.mark.parametrize("reader", NAMED_READERS)
    def test_maps_each_named_reader(self, reader: Reader) -> None:
        assert ReaderSet.from_names([reader.value]) == single(reader)

    @pytest.mark.parametrize("order", list(permutations(NAMED_READER_NAMES)))
    def test_names_in_any_order_give_the_set_in_declaration_order(
        self, order: tuple[str, ...]
    ) -> None:
        readers = ReaderSet.from_names(order)

        assert readers == ReaderSet(NAMED_READERS)
        assert readers.readers == NAMED_READERS

    def test_accepts_any_iterable_of_names(self) -> None:
        expected = ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4))

        assert ReaderSet.from_names(("spark-4", "athena-v3")) == expected
        assert ReaderSet.from_names(iter(["spark-4", "athena-v3"])) == expected
        assert ReaderSet.from_names({"spark-4", "athena-v3"}) == expected
        assert (
            ReaderSet.from_names(name for name in ["spark-4", "athena-v3"]) == expected
        )

    def test_rejects_an_empty_list_of_names(self) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names([])

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(["spark-4", "spark-4"], id="named-twice"),
            pytest.param(["athena-v3", "spark-4", "athena-v3"], id="named-twice-among"),
            pytest.param(["unknown", "unknown"], id="unknown-twice"),
        ],
    )
    def test_rejects_duplicate_names(self, names: list[str]) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names(names)

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(["unknown", "spark-4"], id="unknown-first"),
            pytest.param(["spark-4", "unknown"], id="unknown-last"),
            pytest.param(["athena-v3", "unknown", "hive-3"], id="unknown-between"),
        ],
    )
    def test_rejects_unknown_combined_with_named_readers(
        self, names: list[str]
    ) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names(names)

    @pytest.mark.parametrize("name", UNKNOWN_NAMES)
    def test_rejects_a_name_that_is_not_exactly_a_reader_value(self, name: str) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names([name])

    @pytest.mark.parametrize("name", UNKNOWN_NAMES)
    def test_rejects_an_unrecognised_name_among_valid_ones(self, name: str) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names(["athena-v3", name, "spark-4"])

    def test_names_every_unrecognised_name_in_the_order_given(self) -> None:
        with pytest.raises(ReaderSetError) as raised:
            ReaderSet.from_names(["zeta", "athena-v3", "alpha"])

        message = str(raised.value)
        assert "zeta" in message
        assert "alpha" in message
        assert message.index("zeta") < message.index("alpha")

    def test_names_every_unrecognised_name_when_given_a_single_pass_iterable(
        self,
    ) -> None:
        names = (name for name in ["zeta", "athena-v3", "alpha"])

        with pytest.raises(ReaderSetError) as raised:
            ReaderSet.from_names(names)

        assert "zeta" in str(raised.value)
        assert "alpha" in str(raised.value)

    def test_does_not_blame_valid_names(self) -> None:
        with pytest.raises(ReaderSetError) as raised:
            ReaderSet.from_names(["zeta", "spark-3.5"])

        message = str(raised.value)
        assert "zeta" in message
        assert "spark-3.5" not in message.replace(KNOWN_READER_NAMES, "")

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(
                ["spark-4", "spark-4", "zeta"], id="duplicate-and-unrecognised"
            ),
            pytest.param(
                ["unknown", "spark-4", "zeta"], id="unknown-with-named-and-unrecognised"
            ),
            pytest.param(
                ["zeta", "unknown", "unknown"], id="unknown-twice-and-unrecognised"
            ),
        ],
    )
    def test_reports_unrecognised_names_before_any_other_problem(
        self, names: list[str]
    ) -> None:
        with pytest.raises(ReaderSetError) as raised:
            ReaderSet.from_names(names)

        message = str(raised.value).replace(KNOWN_READER_NAMES, "")
        assert "zeta" in message
        assert "duplicate" not in message
        assert "combined" not in message
        assert not any(reader_name in message for reader_name in READER_NAMES)

    @pytest.mark.parametrize("text", ["spark-4", "unknown", ""])
    def test_rejects_a_single_text_given_instead_of_a_list_of_names(
        self, text: str
    ) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names(text)

    @pytest.mark.parametrize("name", UNKNOWN_NAMES)
    def test_lists_the_known_reader_names_for_an_unrecognised_name(
        self, name: str
    ) -> None:
        with pytest.raises(ReaderSetError) as raised:
            ReaderSet.from_names([name])

        assert KNOWN_READER_NAMES in str(raised.value)

    @given(reader_name_lists)
    def test_gives_the_same_set_as_listing_the_readers_directly(
        self, names: list[str]
    ) -> None:
        listed = tuple(Reader(name) for name in names)

        from_names = ReaderSet.from_names(names)

        assert from_names == ReaderSet(listed)
        assert hash(from_names) == hash(ReaderSet(listed))
        assert from_names.readers == tuple(
            reader for reader in NAMED_READERS if reader in listed
        )

    @given(reader_name_lists)
    def test_listing_any_subset_of_names_in_reverse_gives_the_same_set(
        self, names: list[str]
    ) -> None:
        assert ReaderSet.from_names(names) == ReaderSet.from_names(reversed(names))

    @given(unlisted_names)
    def test_rejects_any_text_that_is_not_a_reader_value(self, name: str) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names([name])

    @given(reader_name_lists, unlisted_names)
    def test_rejects_any_unrecognised_text_among_valid_names(
        self, names: list[str], name: str
    ) -> None:
        with pytest.raises(ReaderSetError):
            ReaderSet.from_names([*names, name])


class TestReaderCompatibilityForParquet:
    @pytest.mark.parametrize(
        ("file_type", "table_type", "reader", "expected"), PARQUET_CASES
    )
    def test_follows_the_reader_safety_matrix(
        self, file_type: str, table_type: str, reader: Reader, expected: bool
    ) -> None:
        verdict = verdict_for(PARQUET, file_type, table_type, single(reader))

        assert verdict.safe is expected
        assert (verdict.reason is None) is expected


class TestReaderCompatibilityForTextFormats:
    @pytest.mark.parametrize("storage", TEXT_FORMATS)
    @pytest.mark.parametrize("reader", NAMED_READERS)
    @pytest.mark.parametrize(("file_type", "table_type", "expected"), TEXT_CASES)
    def test_follows_the_reader_safety_matrix(
        self,
        storage: FileFormat,
        reader: Reader,
        file_type: str,
        table_type: str,
        expected: bool,
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, single(reader))

        assert verdict.safe is expected
        assert (verdict.reason is None) is expected


class TestReaderCompatibilityForUnknownReaders:
    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize(("file_type", "table_type"), SMALL_INTEGER_WIDENINGS)
    def test_accepts_small_integer_widening_in_every_format(
        self, storage: FileFormat, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, ReaderSet.unknown())

        assert verdict == CompatibilityVerdict(True, None)

    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize(("file_type", "table_type"), UNKNOWN_READER_UNSAFE_PAIRS)
    def test_rejects_every_other_widening_even_in_text_formats(
        self, storage: FileFormat, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, ReaderSet.unknown())

        assert not verdict.safe
        assert verdict.reason is not None


class TestReaderCompatibilityForReaderSets:
    @pytest.mark.parametrize(
        ("storage", "file_type", "table_type", "readers", "expected"),
        [
            pytest.param(
                PARQUET,
                "int",
                "bigint",
                ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4)),
                SAFE,
                id="bigint-is-safe-for-athena-and-spark-4",
            ),
            pytest.param(
                PARQUET,
                "int",
                "bigint",
                ReaderSet((Reader.ATHENA_V3, Reader.SPARK_3_5)),
                UNSAFE,
                id="bigint-is-unsafe-when-spark-3-5-is-listed",
            ),
            pytest.param(
                PARQUET,
                "int",
                "bigint",
                ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4, Reader.HIVE_3)),
                UNSAFE,
                id="bigint-is-unsafe-when-hive-3-is-listed",
            ),
            pytest.param(
                PARQUET,
                "int",
                "bigint",
                ReaderSet(NAMED_READERS),
                UNSAFE,
                id="bigint-is-unsafe-for-every-named-reader",
            ),
            pytest.param(
                PARQUET,
                "decimal(10,2)",
                "decimal(12,2)",
                single(Reader.SPARK_4),
                SAFE,
                id="decimal-is-safe-for-spark-4-alone",
            ),
            pytest.param(
                PARQUET,
                "decimal(10,2)",
                "decimal(12,2)",
                ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4)),
                UNSAFE,
                id="decimal-is-unsafe-when-athena-is-listed",
            ),
            pytest.param(
                PARQUET,
                "varchar(10)",
                "string",
                ReaderSet(NAMED_READERS),
                SAFE,
                id="varchar-is-safe-for-every-named-reader",
            ),
            pytest.param(
                PARQUET,
                "char(3)",
                "string",
                ReaderSet(NAMED_READERS),
                UNSAFE,
                id="char-is-unsafe-for-every-named-reader",
            ),
            pytest.param(
                CSV,
                "int",
                "bigint",
                ReaderSet(NAMED_READERS),
                SAFE,
                id="csv-bigint-is-safe-for-every-named-reader",
            ),
            pytest.param(
                JSON,
                "decimal(10,2)",
                "decimal(12,2)",
                ReaderSet(NAMED_READERS),
                SAFE,
                id="json-decimal-is-safe-for-every-named-reader",
            ),
        ],
    )
    def test_is_safe_only_when_every_reader_is_safe(
        self,
        storage: FileFormat,
        file_type: str,
        table_type: str,
        readers: ReaderSet,
        expected: bool,
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, readers)

        assert verdict.safe is expected
        assert (verdict.reason is None) is expected


class TestReaderCompatibilityOutsideTheMatrix:
    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize("reader", NAMED_READERS)
    @pytest.mark.parametrize(("file_type", "table_type"), PAIRS_OUTSIDE_THE_MATRIX)
    def test_rejects_pairs_that_are_not_a_listed_widening(
        self, storage: FileFormat, reader: Reader, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, single(reader))

        assert not verdict.safe
        assert verdict.reason is not None

    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize(("file_type", "table_type"), PAIRS_OUTSIDE_THE_MATRIX)
    def test_rejects_pairs_that_are_not_a_listed_widening_for_unknown_readers(
        self, storage: FileFormat, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, ReaderSet.unknown())

        assert not verdict.safe


class TestCompatibilityVerdictReason:
    @pytest.mark.parametrize(
        ("storage", "file_type", "table_type", "readers", "reason"),
        [
            pytest.param(
                PARQUET,
                "int",
                "bigint",
                single(Reader.SPARK_3_5),
                "readerUnsafe:parquet:int->bigint",
                id="parquet-int-to-bigint",
            ),
            pytest.param(
                PARQUET,
                "int",
                "bigint",
                ReaderSet((Reader.ATHENA_V3, Reader.SPARK_3_5, Reader.SPARK_4)),
                "readerUnsafe:parquet:int->bigint",
                id="names-the-types-not-the-failing-reader",
            ),
            pytest.param(
                PARQUET,
                "decimal(10,2)",
                "decimal(12,2)",
                single(Reader.ATHENA_V3),
                "readerUnsafe:parquet:decimal(10,2)->decimal(12,2)",
                id="parquet-decimal-widening",
            ),
            pytest.param(
                PARQUET,
                "bigint",
                "int",
                single(Reader.SPARK_4),
                "readerUnsafe:parquet:bigint->int",
                id="parquet-narrowing",
            ),
            pytest.param(
                PARQUET,
                "array<int>",
                "array<bigint>",
                single(Reader.SPARK_4),
                "readerUnsafe:parquet:array<int>->array<bigint>",
                id="parquet-nested-types",
            ),
            pytest.param(
                CSV,
                "char(3)",
                "string",
                single(Reader.SPARK_4),
                "readerUnsafe:csv:char(3)->string",
                id="csv-char",
            ),
            pytest.param(
                CSV,
                "float",
                "double",
                ReaderSet.unknown(),
                "readerUnsafe:csv:float->double",
                id="csv-unknown-reader",
            ),
            pytest.param(
                JSON,
                "int",
                "bigint",
                ReaderSet.unknown(),
                "readerUnsafe:json:int->bigint",
                id="json-unknown-reader",
            ),
            pytest.param(
                JSON,
                "varchar(20)",
                "varchar(10)",
                single(Reader.HIVE_3),
                "readerUnsafe:json:varchar(20)->varchar(10)",
                id="json-narrowing",
            ),
        ],
    )
    def test_names_the_format_and_both_types_when_unsafe(
        self,
        storage: FileFormat,
        file_type: str,
        table_type: str,
        readers: ReaderSet,
        reason: str,
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, readers)

        assert verdict == CompatibilityVerdict(False, reason)

    def test_has_no_reason_when_safe(self) -> None:
        verdict = verdict_for(PARQUET, "int", "bigint", single(Reader.SPARK_4))

        assert verdict == CompatibilityVerdict(True, None)

    def test_attributes_cannot_be_reassigned(self) -> None:
        verdict = verdict_for(PARQUET, "int", "bigint", single(Reader.SPARK_4))
        attribute = "safe"

        with pytest.raises(FrozenInstanceError):
            setattr(verdict, attribute, False)


class TestReaderSetAsValue:
    def test_looks_up_the_same_dictionary_entry_whatever_the_listing_order(
        self,
    ) -> None:
        labels = {ReaderSet((Reader.SPARK_4, Reader.ATHENA_V3)): "modern"}

        assert labels[ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4))] == "modern"
        assert single(Reader.ATHENA_V3) not in labels

    def test_unknown_sets_built_separately_are_equal_with_equal_hashes(self) -> None:
        first = ReaderSet.unknown()
        second = ReaderSet((Reader.UNKNOWN,))

        assert first == second
        assert hash(first) == hash(second)

    def test_can_be_iterated_more_than_once(self) -> None:
        readers = ReaderSet((Reader.HIVE_3, Reader.SPARK_4))

        assert list(readers) == list(readers) == [Reader.SPARK_4, Reader.HIVE_3]

    @given(reader_lists)
    def test_keeps_any_subset_of_named_readers_in_declaration_order(
        self, listed: list[Reader]
    ) -> None:
        readers = ReaderSet(tuple(listed))

        assert readers.readers == tuple(
            reader for reader in NAMED_READERS if reader in listed
        )
        assert not readers.is_unknown

    @given(reader_lists)
    def test_listing_any_subset_in_reverse_gives_the_same_set(
        self, listed: list[Reader]
    ) -> None:
        forward = ReaderSet(tuple(listed))
        backward = ReaderSet(tuple(reversed(listed)))

        assert forward == backward
        assert hash(forward) == hash(backward)


class TestReaderCompatibilityForConfiguredFormats:
    @pytest.mark.parametrize(("storage", "format_name"), CONFIGURED_TEXT_FORMATS)
    @pytest.mark.parametrize("reader", NAMED_READERS)
    def test_follows_the_text_matrix_whatever_the_format_options(
        self, storage: FileFormat, format_name: str, reader: Reader
    ) -> None:
        widening = verdict_for(
            storage, "decimal(10,2)", "decimal(12,2)", single(reader)
        )
        char = verdict_for(storage, "char(3)", "string", single(reader))

        assert widening == CompatibilityVerdict(True, None)
        assert char == CompatibilityVerdict(
            False, f"readerUnsafe:{format_name}:char(3)->string"
        )

    @pytest.mark.parametrize(("storage", "format_name"), CONFIGURED_TEXT_FORMATS)
    def test_names_the_format_kind_for_unknown_readers(
        self, storage: FileFormat, format_name: str
    ) -> None:
        verdict = verdict_for(storage, "int", "bigint", ReaderSet.unknown())

        assert verdict == CompatibilityVerdict(
            False, f"readerUnsafe:{format_name}:int->bigint"
        )


class TestReaderCompatibilityForIdenticalTypes:
    @pytest.mark.parametrize(("storage", "format_name"), FORMATS_BY_NAME)
    @pytest.mark.parametrize("readers", READER_SETS)
    @pytest.mark.parametrize("type_text", IDENTICAL_TYPES)
    def test_an_unchanged_type_is_not_a_widening(
        self, storage: FileFormat, format_name: str, readers: ReaderSet, type_text: str
    ) -> None:
        verdict = verdict_for(storage, type_text, type_text, readers)

        assert verdict == CompatibilityVerdict(
            False, f"readerUnsafe:{format_name}:{type_text}->{type_text}"
        )


class TestReaderCompatibilityForDecimals:
    @pytest.mark.parametrize(("file_type", "table_type"), WIDER_DECIMALS)
    def test_parquet_trusts_a_wider_decimal_only_on_spark_4(
        self, file_type: str, table_type: str
    ) -> None:
        trusted = [
            reader
            for reader in NAMED_READERS
            if verdict_for(PARQUET, file_type, table_type, single(reader)).safe
        ]

        assert trusted == [Reader.SPARK_4]

    @pytest.mark.parametrize("storage", TEXT_FORMATS)
    @pytest.mark.parametrize(("file_type", "table_type"), WIDER_DECIMALS)
    def test_text_formats_trust_a_wider_decimal_on_every_named_reader(
        self, storage: FileFormat, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, ReaderSet(NAMED_READERS))

        assert verdict == CompatibilityVerdict(True, None)

    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize(("file_type", "table_type"), WIDER_DECIMALS)
    def test_unknown_readers_distrust_a_wider_decimal(
        self, storage: FileFormat, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, ReaderSet.unknown())

        assert not verdict.safe

    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize("reader", NAMED_READERS)
    @pytest.mark.parametrize(("file_type", "table_type"), NOT_WIDER_DECIMALS)
    def test_distrusts_a_decimal_that_is_not_wider_in_both_scale_and_integral_digits(
        self, storage: FileFormat, reader: Reader, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, single(reader))

        assert not verdict.safe
        assert verdict.reason is not None


class TestReaderCompatibilityForUnrelatedTypes:
    @pytest.mark.parametrize("storage", ALL_FORMATS)
    @pytest.mark.parametrize("readers", [ReaderSet.unknown(), ReaderSet(NAMED_READERS)])
    @pytest.mark.parametrize(("file_type", "table_type"), UNRELATED_PAIRS)
    def test_rejects_conversions_the_matrix_does_not_list(
        self, storage: FileFormat, readers: ReaderSet, file_type: str, table_type: str
    ) -> None:
        verdict = verdict_for(storage, file_type, table_type, readers)

        assert not verdict.safe
        assert verdict.reason is not None


class TestReaderCompatibilityProperties:
    @given(format_choices, type_choices, type_choices, reader_lists)
    def test_a_reader_set_is_safe_only_when_each_of_its_readers_is_safe_alone(
        self,
        storage_choice: tuple[FileFormat, str],
        file_type: str,
        table_type: str,
        listed: list[Reader],
    ) -> None:
        storage, _ = storage_choice

        verdict = verdict_for(storage, file_type, table_type, ReaderSet(tuple(listed)))

        assert verdict.safe is all(
            verdict_for(storage, file_type, table_type, single(reader)).safe
            for reader in listed
        )

    @given(format_choices, type_choices, type_choices, reader_lists)
    def test_a_verdict_is_either_safe_without_reason_or_names_format_and_types(
        self,
        storage_choice: tuple[FileFormat, str],
        file_type: str,
        table_type: str,
        listed: list[Reader],
    ) -> None:
        storage, format_name = storage_choice

        verdict = verdict_for(storage, file_type, table_type, ReaderSet(tuple(listed)))

        assert verdict.reason == (
            None
            if verdict.safe
            else f"readerUnsafe:{format_name}:{file_type}->{table_type}"
        )

    @given(type_choices, type_choices, reader_lists)
    def test_text_formats_agree_and_are_never_stricter_than_parquet(
        self, file_type: str, table_type: str, listed: list[Reader]
    ) -> None:
        readers = ReaderSet(tuple(listed))

        parquet = verdict_for(PARQUET, file_type, table_type, readers).safe
        csv = verdict_for(CSV, file_type, table_type, readers).safe
        json = verdict_for(JSON, file_type, table_type, readers).safe

        assert csv is json
        assert csv or not parquet

    @given(format_choices, type_choices, type_choices)
    def test_unknown_readers_are_never_safer_than_every_named_reader(
        self, storage_choice: tuple[FileFormat, str], file_type: str, table_type: str
    ) -> None:
        storage, _ = storage_choice

        unknown = verdict_for(storage, file_type, table_type, ReaderSet.unknown())
        every_named = verdict_for(
            storage, file_type, table_type, ReaderSet(NAMED_READERS)
        )

        assert every_named.safe or not unknown.safe
