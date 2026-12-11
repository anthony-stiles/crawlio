import pytest
from crawlio.domain.layout import (
    BucketNameError,
    LayoutMismatch,
    ObjectClassification,
    PartitionKey,
    PartitionKeyError,
    PartitionLayout,
    S3Location,
    S3LocationError,
)
from hypothesis import example, given
from hypothesis import strategies as st

HOURLY_ARRIVAL_LAYOUT = PartitionLayout(
    (
        PartitionKey("arrivalyear", "arrivalYear={value}", r"\d{4}"),
        PartitionKey("arrivalmonth", "arrivalMonth={value}", r"\d{2}"),
        PartitionKey("arrivalday", "arrivalDay={value}", r"\d{2}"),
        PartitionKey("arrivalhour", "arrivalHour={value}", r"\d{2}"),
    )
)
HOURLY_ARRIVAL_DIRECTORY = (
    "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/"
)
DATA_FILE_NAME = "part-0.parquet"
LAKE_BUCKET = "example-lake"
RESERVED_BUCKET_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")
RESERVED_BUCKET_SUFFIXES = ("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")
VALID_BUCKETS = [
    pytest.param("example-lake", id="conventional"),
    pytest.param("abc", id="shortest"),
    pytest.param("a" * 63, id="longest"),
    pytest.param("example.lake.bucket", id="dotted"),
    pytest.param("example-lake2", id="trailing-digit"),
    pytest.param("1example", id="leading-digit"),
    pytest.param("example-xn--lake", id="xn-marker-away-from-the-start"),
    pytest.param("example-s3alias-lake", id="alias-marker-away-from-the-end"),
    pytest.param("sthreelake", id="sthree-without-the-hyphen"),
]
INVALID_BUCKETS = [
    pytest.param("ab", id="two-characters"),
    pytest.param("a" * 64, id="sixty-four-characters"),
    pytest.param("Example-Lake", id="uppercase"),
    pytest.param("example_lake", id="underscore"),
    pytest.param(".example-lake", id="leading-dot"),
    pytest.param("-example-lake", id="leading-hyphen"),
    pytest.param("example-lake.", id="trailing-dot"),
    pytest.param("example-lake-", id="trailing-hyphen"),
    pytest.param("example..lake", id="adjacent-dots"),
    pytest.param("192.168.5.4", id="ipv4-shaped"),
    pytest.param("xn--example-lake", id="xn-prefix"),
    pytest.param("sthree-example-lake", id="sthree-prefix"),
    pytest.param("amzn-s3-demo-lake", id="demo-prefix"),
    pytest.param("example-lake-s3alias", id="alias-suffix"),
    pytest.param("example-lake--ol-s3", id="object-lambda-suffix"),
    pytest.param("example-lake.mrap", id="multi-region-access-point-suffix"),
    pytest.param("example-lake--x-s3", id="directory-bucket-suffix"),
    pytest.param("example-lake--table-s3", id="table-bucket-suffix"),
]
UNUSUAL_KEY_PREFIXES = [
    pytest.param("line\nfeed/", id="line-feed-inside-a-segment"),
    pytest.param("\n/", id="segment-of-only-a-line-feed"),
    pytest.param("a/\n/b/", id="line-feed-segment-between-names"),
    pytest.param("carriage\rreturn/", id="carriage-return"),
    pytest.param("windows\r\nbreak/", id="carriage-return-line-feed"),
    pytest.param("tab\tseparated/", id="tab"),
    pytest.param("nul\x00byte/", id="nul"),
    pytest.param("unit\x1fseparator/", id="unit-separator"),
    pytest.param("next\x85line/", id="next-line"),
    pytest.param("line\u2028separator/", id="line-separator"),
    pytest.param("with space/", id="space"),
    pytest.param(" leading/trailing /", id="spaces-at-the-edges"),
    pytest.param("ünï/日本語/😀/", id="unicode"),
]


def has_no_reserved_affix(bucket: str) -> bool:
    return not bucket.startswith(RESERVED_BUCKET_PREFIXES) and not bucket.endswith(
        RESERVED_BUCKET_SUFFIXES
    )


valid_bucket_names = st.from_regex(
    r"[a-z0-9][a-z0-9-]{1,40}[a-z0-9]", fullmatch=True
).filter(has_no_reserved_affix)
key_prefixes = st.from_regex(r"([^/]+/)*", fullmatch=True)
key_segments = st.text(st.characters(exclude_characters="/"), min_size=1)


class TestS3Location:
    def test_parses_uri_and_normalises_prefix(self) -> None:
        location = S3Location.parse("s3://bucket/lake/stock_levels")

        assert location == S3Location("bucket", "lake/stock_levels/")
        assert location.uri == "s3://bucket/lake/stock_levels/"

    def test_contains_and_relativises_keys(self) -> None:
        location = S3Location("bucket", "lake/t/")

        assert location.contains("bucket", "lake/t/a=1/f.parquet")
        assert not location.contains("bucket", "lake/t2/a=1/f.parquet")
        assert not location.contains("other", "lake/t/a=1/f.parquet")
        assert location.relative("lake/t/a=1/f.parquet") == "a=1/f.parquet"

    @pytest.mark.parametrize(
        "uri", ["http://bucket/x", "example-lake/key", "s3://", "s3:///key"]
    )
    def test_rejects_invalid_uris(self, uri: str) -> None:
        with pytest.raises(S3LocationError):
            S3Location.parse(uri)

    def test_rejects_an_empty_bucket(self) -> None:
        with pytest.raises(S3LocationError):
            S3Location("", "lake/t/")


class TestS3LocationErrors:
    def test_s3_location_error_is_a_value_error(self) -> None:
        assert issubclass(S3LocationError, ValueError)

    def test_bucket_name_error_is_an_s3_location_error(self) -> None:
        assert issubclass(BucketNameError, S3LocationError)


class TestS3LocationBucketNames:
    @pytest.mark.parametrize("bucket", VALID_BUCKETS)
    def test_constructor_accepts_valid_bucket_names(self, bucket: str) -> None:
        location = S3Location(bucket, "lake/t/")

        assert location.bucket == bucket

    @pytest.mark.parametrize("bucket", VALID_BUCKETS)
    def test_parse_accepts_valid_bucket_names(self, bucket: str) -> None:
        location = S3Location.parse(f"s3://{bucket}/lake/t/")

        assert location == S3Location(bucket, "lake/t/")
        assert location.uri == f"s3://{bucket}/lake/t/"

    @pytest.mark.parametrize("bucket", VALID_BUCKETS)
    def test_parse_accepts_valid_bucket_names_without_a_key_prefix(
        self, bucket: str
    ) -> None:
        assert S3Location.parse(f"s3://{bucket}") == S3Location(bucket, "")

    @pytest.mark.parametrize("bucket", INVALID_BUCKETS)
    def test_constructor_rejects_bucket_names_that_break_the_naming_rules(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", INVALID_BUCKETS)
    def test_parse_rejects_bucket_names_that_break_the_naming_rules(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")

    @pytest.mark.parametrize("bucket", INVALID_BUCKETS)
    def test_parse_rejects_invalid_bucket_names_without_a_key_prefix(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}")

    @pytest.mark.parametrize("bucket", INVALID_BUCKETS)
    def test_bucket_name_error_names_the_bucket_from_the_constructor(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location(bucket, "lake/t/")

        assert bucket in str(error.value)

    @pytest.mark.parametrize("bucket", INVALID_BUCKETS)
    def test_bucket_name_error_names_the_bucket_from_parse(self, bucket: str) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location.parse(f"s3://{bucket}/lake/t/")

        assert bucket in str(error.value)

    @given(valid_bucket_names)
    def test_parses_and_round_trips_any_clearly_valid_bucket_name(
        self, bucket: str
    ) -> None:
        uri = f"s3://{bucket}/lake/t/"

        location = S3Location.parse(uri)

        assert location.bucket == bucket
        assert location.uri == uri


class TestPartitionLayout:
    def test_parses_hive_style_path(self) -> None:
        parsed = HOURLY_ARRIVAL_LAYOUT.parse(
            "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/part-0.snappy.parquet"
        )

        assert parsed.values == ("2026", "10", "27", "14")
        assert (
            parsed.directory
            == "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/"
        )
        assert parsed.file_name == "part-0.snappy.parquet"
        assert parsed.as_dict(HOURLY_ARRIVAL_LAYOUT) == {
            "arrivalyear": "2026",
            "arrivalmonth": "10",
            "arrivalday": "27",
            "arrivalhour": "14",
        }

    def test_parses_positional_layout(self) -> None:
        layout = PartitionLayout(
            (PartitionKey("dt", "{value}"), PartitionKey("region", "{value}"))
        )

        assert layout.parse("2026-10-27/us/file.csv").values == ("2026-10-27", "us")

    def test_unpartitioned_layout_accepts_files_at_root_only(self) -> None:
        layout = PartitionLayout(())

        assert layout.parse("file.parquet").values == ()
        with pytest.raises(LayoutMismatch):
            layout.parse("nested/file.parquet")

    @pytest.mark.parametrize(
        "relative",
        [
            "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/file.parquet",
            "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/extra/file.parquet",
            "arrivalMonth=10/arrivalYear=2026/arrivalDay=27/arrivalHour=14/file.parquet",
            "arrivalYear=26/arrivalMonth=10/arrivalDay=27/arrivalHour=14/file.parquet",
            "arrivalYear=/arrivalMonth=10/arrivalDay=27/arrivalHour=14/file.parquet",
        ],
    )
    def test_rejects_paths_that_do_not_match(self, relative: str) -> None:
        with pytest.raises(LayoutMismatch):
            HOURLY_ARRIVAL_LAYOUT.parse(relative)

    def test_renders_partition_directory_from_values(self) -> None:
        assert (
            HOURLY_ARRIVAL_LAYOUT.render(("2026", "10", "27", "14"))
            == "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/"
        )

    def test_rejects_template_without_placeholder(self) -> None:
        with pytest.raises(ValueError):
            PartitionKey("dt", "dt=")


class TestObjectClassification:
    @pytest.mark.parametrize(
        ("relative", "expected"),
        [
            ("a=1/file.parquet", ObjectClassification.DATA),
            ("a=1/_SUCCESS", ObjectClassification.HIDDEN),
            ("a=1/.part.crc", ObjectClassification.HIDDEN),
            ("a=1/_temporary/0/file.parquet", ObjectClassification.HIDDEN),
            ("a=1_$folder$", ObjectClassification.HIDDEN),
            ("a=1/", ObjectClassification.DIRECTORY_MARKER),
            ("", ObjectClassification.DIRECTORY_MARKER),
        ],
    )
    def test_classifies_objects(
        self, relative: str, expected: ObjectClassification
    ) -> None:
        assert ObjectClassification.of(relative) is expected


class TestObjectClassificationBoundaries:
    @pytest.mark.parametrize(
        ("relative", "expected"),
        [
            ("_SUCCESS", ObjectClassification.HIDDEN),
            (".hidden/x.parquet", ObjectClassification.HIDDEN),
            ("a=1/b=2_$folder$", ObjectClassification.HIDDEN),
            ("data_file.parquet", ObjectClassification.DATA),
            ("a=1/part_0.parquet", ObjectClassification.DATA),
            ("dt=__HIVE_DEFAULT_PARTITION__/f.parquet", ObjectClassification.DATA),
            ("a=1/sub/", ObjectClassification.DIRECTORY_MARKER),
        ],
    )
    def test_classifies_boundary_objects(
        self, relative: str, expected: ObjectClassification
    ) -> None:
        assert ObjectClassification.of(relative) is expected


class TestS3LocationRoot:
    def test_bucket_only_uri_has_an_empty_prefix(self) -> None:
        location = S3Location.parse("s3://bucket")

        assert location.prefix == ""
        assert location.uri == "s3://bucket/"

    def test_trailing_slash_does_not_change_a_bucket_only_uri(self) -> None:
        assert S3Location.parse("s3://bucket/") == S3Location.parse("s3://bucket")

    @pytest.mark.parametrize("key", ["file.parquet", "a=1/f.parquet", "deep/er/f"])
    def test_root_location_contains_every_key_in_its_bucket_only(
        self, key: str
    ) -> None:
        root = S3Location.parse("s3://bucket")

        assert root.contains("bucket", key)
        assert not root.contains("other", key)

    @pytest.mark.parametrize(
        ("prefix", "key"),
        [
            ("", "file.parquet"),
            ("", "a=1/f.parquet"),
            ("lake/t/", "lake/t/a=1/f.parquet"),
            ("lake/t/", "lake/t/"),
        ],
    )
    def test_key_for_inverts_relative(self, prefix: str, key: str) -> None:
        location = S3Location("bucket", prefix)

        assert location.key_for(location.relative(key)) == key

    @given(st.text())
    def test_any_relative_path_survives_a_trip_through_key_for(
        self, relative: str
    ) -> None:
        location = S3Location("bucket", "lake/t/")

        key = location.key_for(relative)

        assert location.contains("bucket", key)
        assert location.relative(key) == relative


class TestS3LocationKeyCharacters:
    @pytest.mark.parametrize("prefix", UNUSUAL_KEY_PREFIXES)
    def test_parses_prefixes_whose_segments_hold_any_character_but_the_separator(
        self, prefix: str
    ) -> None:
        location = S3Location.parse(f"s3://{LAKE_BUCKET}/{prefix}")

        assert location == S3Location(LAKE_BUCKET, prefix)
        assert location.uri == f"s3://{LAKE_BUCKET}/{prefix}"

    @pytest.mark.parametrize(
        ("uri_prefix", "expected_prefix"),
        [
            pytest.param("a\nb", "a\nb/", id="line-feed-inside"),
            pytest.param(
                "lake\n", "lake\n/", id="trailing-line-feed-is-a-key-character"
            ),
            pytest.param("lake\r", "lake\r/", id="trailing-carriage-return"),
            pytest.param("\n", "\n/", id="only-a-line-feed"),
            pytest.param("a/\tb", "a/\tb/", id="tab-in-the-last-segment"),
        ],
    )
    def test_appends_the_missing_trailing_slash_after_control_characters(
        self, uri_prefix: str, expected_prefix: str
    ) -> None:
        location = S3Location.parse(f"s3://{LAKE_BUCKET}/{uri_prefix}")

        assert location.prefix == expected_prefix

    def test_parses_the_bucket_root_of_a_conventional_bucket_name(self) -> None:
        location = S3Location.parse(f"s3://{LAKE_BUCKET}/")

        assert location == S3Location(LAKE_BUCKET, "")

    def test_keeps_a_line_feed_prefix_scoped_to_its_own_keys(self) -> None:
        location = S3Location.parse(f"s3://{LAKE_BUCKET}/a\nb/")

        assert location.contains(LAKE_BUCKET, "a\nb/f.parquet")
        assert not location.contains(LAKE_BUCKET, "a/b/f.parquet")
        assert location.relative("a\nb/f.parquet") == "f.parquet"

    @given(valid_bucket_names, st.lists(key_segments, min_size=1, max_size=5))
    def test_round_trips_the_bucket_and_prefix_of_any_segments(
        self, bucket: str, segments: list[str]
    ) -> None:
        prefix = "/".join(segments) + "/"

        location = S3Location.parse(f"s3://{bucket}/{prefix}")

        assert location.bucket == bucket
        assert location.prefix == prefix

    @given(valid_bucket_names, key_prefixes)
    @example("example-lake", "a\nb/")
    @example("example-lake", "\n/")
    def test_parses_every_valid_bucket_with_any_slash_terminated_key_prefix(
        self, bucket: str, prefix: str
    ) -> None:
        uri = f"s3://{bucket}/{prefix}"

        assert S3Location.parse(uri).uri == uri


GROUP_LEVELS_EXHAUSTING_THE_COMPILER = 100_000
SHORT_PATTERNS_THE_COMPILER_REJECTS = [
    pytest.param("(?u)sku", id="unicode-flag-against-the-ascii-flag"),
    pytest.param("(?iu)sku", id="unicode-flag-among-other-flags"),
    pytest.param("(?i)(?u)sku", id="unicode-flag-in-a-second-flag-group"),
    pytest.param("(?L)sku", id="locale-flag-on-a-text-pattern"),
    pytest.param("sku(?u)", id="flag-group-after-the-start"),
    pytest.param("a{99999999999}", id="repetition-count-overflow"),
]
PATTERNS_THE_COMPILER_REJECTS = [
    *SHORT_PATTERNS_THE_COMPILER_REJECTS,
    pytest.param(
        "(" * GROUP_LEVELS_EXHAUSTING_THE_COMPILER
        + ")" * GROUP_LEVELS_EXHAUSTING_THE_COMPILER,
        id="group-nesting-exhausting-the-compiler",
    ),
]


class TestPartitionKeyValidation:
    def test_partition_key_error_is_a_value_error(self) -> None:
        assert issubclass(PartitionKeyError, ValueError)

    @pytest.mark.parametrize(
        "segment", ["dt=", "", "{value}-{value}", "dt={value}_{value}"]
    )
    def test_rejects_segments_without_exactly_one_placeholder(
        self, segment: str
    ) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey("dt", segment)

    @pytest.mark.parametrize("pattern", [r"(\d", "[", r"(?P<value>\d+)"])
    def test_rejects_patterns_that_cannot_compile_into_the_segment_matcher(
        self, pattern: str
    ) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey("dt", "dt={value}", pattern)

    def test_hive_constructor_rejects_invalid_patterns(self) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey.hive("dt", pattern="[")

    @pytest.mark.parametrize("pattern", PATTERNS_THE_COMPILER_REJECTS)
    def test_wraps_every_compiler_rejection_in_a_partition_key_error(
        self, pattern: str
    ) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey("event_time", "event_time={value}", pattern)

    @pytest.mark.parametrize("pattern", SHORT_PATTERNS_THE_COMPILER_REJECTS)
    def test_names_the_key_and_the_pattern_the_compiler_rejected(
        self, pattern: str
    ) -> None:
        with pytest.raises(PartitionKeyError) as raised:
            PartitionKey("event_time", "event_time={value}", pattern)

        assert "event_time" in str(raised.value)
        assert pattern in str(raised.value)


class TestPartitionLayoutKeyNames:
    @pytest.mark.parametrize(
        ("first_name", "second_name"),
        [("dt", "dt"), ("dt", "DT"), ("Dt", "dT"), ("arrivalYear", "arrivalyear")],
    )
    def test_rejects_two_keys_with_the_same_name_ignoring_case(
        self, first_name: str, second_name: str
    ) -> None:
        first = PartitionKey(first_name, "dt={value}")
        second = PartitionKey(second_name, "x={value}")

        with pytest.raises(PartitionKeyError):
            PartitionLayout((first, second))

    def test_rejects_a_repeated_name_that_is_not_adjacent(self) -> None:
        keys = (
            PartitionKey("dt", "dt={value}"),
            PartitionKey("region", "region={value}"),
            PartitionKey("DT", "day={value}"),
        )

        with pytest.raises(PartitionKeyError):
            PartitionLayout(keys)

    def test_rejects_identical_keys(self) -> None:
        key = PartitionKey.hive("dt", pattern=r"\d+")

        with pytest.raises(PartitionKeyError):
            PartitionLayout((key, key))

    def test_accepts_different_names_with_identical_segment_templates(self) -> None:
        layout = PartitionLayout(
            (PartitionKey("dt", "{value}"), PartitionKey("region", "{value}"))
        )

        assert layout.names == ("dt", "region")

    def test_accepts_names_that_differ_by_more_than_case(self) -> None:
        layout = PartitionLayout(
            (PartitionKey("dt", "dt={value}"), PartitionKey("dt2", "dt={value}"))
        )

        assert layout.names == ("dt", "dt2")

    def test_accepts_a_single_key(self) -> None:
        layout = PartitionLayout((PartitionKey("dt", "dt={value}"),))

        assert layout.names == ("dt",)

    def test_empty_layout_remains_valid(self) -> None:
        layout = PartitionLayout(())

        assert layout.names == ()
        assert layout.render(()) == ""


class TestPartitionPatternAnchoring:
    def setup_method(self) -> None:
        self.two_digits = PartitionLayout((PartitionKey("dt", "dt={value}", r"\d{2}"),))
        self.region = PartitionLayout(
            (PartitionKey("region", "region={value}", "us|eu"),)
        )

    def test_accepts_a_value_matching_the_whole_pattern(self) -> None:
        assert self.two_digits.parse("dt=12/f").values == ("12",)

    @pytest.mark.parametrize(
        "relative", ["dt=123/f", "dt=1/f", "dt=ab/f", "dt=12x/f", "xdt=12/f"]
    )
    def test_rejects_values_that_match_only_part_of_the_segment(
        self, relative: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            self.two_digits.parse(relative)

    def test_rejects_a_value_followed_by_a_newline(self) -> None:
        with pytest.raises(LayoutMismatch):
            self.two_digits.parse("dt=12\n/f")

    @pytest.mark.parametrize(
        ("relative", "value"), [("region=us/f", "us"), ("region=eu/f", "eu")]
    )
    def test_alternation_accepts_each_branch(self, relative: str, value: str) -> None:
        assert self.region.parse(relative).values == (value,)

    @pytest.mark.parametrize(
        "relative", ["region=useu/f", "region=usx/f", "region=u/f"]
    )
    def test_alternation_rejects_values_that_combine_or_extend_branches(
        self, relative: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            self.region.parse(relative)


PATTERNS_OUTSIDE_THE_PORTABLE_GRAMMAR = [
    pytest.param("a*+", 2, id="possessive-quantifier"),
    pytest.param(r"\d++", 3, id="possessive-quantifier-after-an-escape"),
    pytest.param(r"\Aa", 0, id="start-of-input-escape"),
    pytest.param(r"a\Z", 1, id="end-of-input-escape"),
    pytest.param(r"a\z", 1, id="lowercase-end-of-input-escape"),
    pytest.param("a{,3}", 1, id="open-lower-bound"),
    pytest.param("a{1001}", 1, id="repetition-count-above-the-limit"),
    pytest.param("a{99999999999}", 1, id="repetition-count-overflow"),
    pytest.param("[a&&b]", 3, id="doubled-ampersand-in-a-class"),
    pytest.param("[a^]", 2, id="caret-after-a-class-member"),
    pytest.param("^*", 1, id="quantified-anchor"),
    pytest.param("(?=a)*", 5, id="quantified-lookahead"),
    pytest.param("]", 0, id="lone-closing-bracket"),
    pytest.param("a}", 1, id="lone-closing-brace"),
    pytest.param(r"a\-b", 1, id="escaped-hyphen-outside-a-class"),
    pytest.param(r"(a)\1", 3, id="numbered-backreference"),
    pytest.param(r"\0", 0, id="null-escape"),
    pytest.param("(?i)a", 0, id="leading-inline-flag"),
    pytest.param("(?P<y>a)", 0, id="python-named-group"),
    pytest.param("(?<y>a)", 0, id="javascript-named-group"),
    pytest.param("x(?i)", 1, id="inline-flag-after-the-start"),
    pytest.param("(?u)sku", 0, id="unicode-flag-against-the-ascii-flag"),
    pytest.param("sku(?u)", 3, id="flag-group-after-the-start"),
    pytest.param("\ud800", 0, id="lone-surrogate"),
    pytest.param(
        "(" * GROUP_LEVELS_EXHAUSTING_THE_COMPILER
        + ")" * GROUP_LEVELS_EXHAUSTING_THE_COMPILER,
        32,
        id="group-nesting-exhausting-the-compiler",
    ),
]
PORTABLE_PATTERN_MATCHES = [
    pytest.param(r"\d{4}", "dt=2024", "2024", id="four-digits"),
    pytest.param(r"(?:19|20)\d{2}", "dt=1999", "1999", id="century-alternation"),
    pytest.param(r"[A-Za-z0-9_\-]+", "dt=ab-1_Z", "ab-1_Z", id="escaped-hyphen"),
    pytest.param("us|eu", "dt=eu", "eu", id="alternation"),
    pytest.param(r"(?!tmp)[a-z]+", "dt=abc", "abc", id="negative-lookahead"),
    pytest.param("a{1000}", "dt=" + "a" * 1000, "a" * 1000, id="largest-count"),
    pytest.param("(" * 32 + "a" + ")" * 32, "dt=a", "a", id="deepest-allowed-nesting"),
]
PORTABLE_PATTERN_MISMATCHES = [
    pytest.param(r"\d{4}", "dt=20245", id="one-digit-too-many"),
    pytest.param(r"\d{4}", "dt=202", id="one-digit-too-few"),
    pytest.param("us|eu", "dt=useu", id="combined-alternatives"),
    pytest.param(r"[A-Za-z0-9_\-]+", "dt=ab/c", id="slash-outside-the-class"),
]


class TestPartitionKeyPortablePatterns:
    @pytest.mark.parametrize(
        ("pattern", "position"), PATTERNS_OUTSIDE_THE_PORTABLE_GRAMMAR
    )
    def test_rejects_a_pattern_outside_the_portable_grammar(
        self, pattern: str, position: int
    ) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey("event_time", "event_time={value}", pattern)

    @pytest.mark.parametrize(
        ("pattern", "position"), PATTERNS_OUTSIDE_THE_PORTABLE_GRAMMAR
    )
    def test_names_the_key_the_pattern_and_the_position_of_the_violation(
        self, pattern: str, position: int
    ) -> None:
        with pytest.raises(PartitionKeyError) as raised:
            PartitionKey("event_time", "event_time={value}", pattern)

        message = str(raised.value)
        assert message.startswith(f"pattern {pattern!r} for 'event_time' is invalid: ")
        assert message.endswith(f" at position {position}")

    @pytest.mark.parametrize(
        ("pattern", "position"), PATTERNS_OUTSIDE_THE_PORTABLE_GRAMMAR
    )
    def test_hive_constructor_rejects_the_pattern_with_the_same_message(
        self, pattern: str, position: int
    ) -> None:
        with pytest.raises(PartitionKeyError) as raised:
            PartitionKey.hive("event_time", pattern=pattern)

        assert str(raised.value).endswith(f" at position {position}")

    def test_layout_cannot_be_built_from_a_key_with_such_a_pattern(self) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionLayout((PartitionKey("dt", "dt={value}", "a*+"),))

    def test_key_without_a_pattern_uses_the_unrestricted_default_matcher(self) -> None:
        key = PartitionKey("dt", "dt={value}")

        assert key.value_in("dt=a*+") == "a*+"
        assert key.value_in("dt=(?<y>a)") == "(?<y>a)"

    @pytest.mark.parametrize(("pattern", "segment", "value"), PORTABLE_PATTERN_MATCHES)
    def test_a_portable_pattern_still_matches_the_whole_value(
        self, pattern: str, segment: str, value: str
    ) -> None:
        key = PartitionKey("dt", "dt={value}", pattern)

        assert key.value_in(segment) == value

    @pytest.mark.parametrize(("pattern", "segment"), PORTABLE_PATTERN_MISMATCHES)
    def test_a_portable_pattern_still_rejects_other_values(
        self, pattern: str, segment: str
    ) -> None:
        key = PartitionKey("dt", "dt={value}", pattern)

        assert key.value_in(segment) is None

    def test_a_portable_pattern_still_parses_a_full_layout(self) -> None:
        layout = PartitionLayout(
            (
                PartitionKey("year", "year={value}", r"\d{4}"),
                PartitionKey("region", "region={value}", "us|eu"),
            )
        )

        assert layout.parse("year=2024/region=eu/part-0.parquet").values == (
            "2024",
            "eu",
        )


class TestPartitionLayoutVerbatimValues:
    @pytest.mark.parametrize(
        ("relative", "value"),
        [
            ("dt=2026-10-27%2000/f", "2026-10-27%2000"),
            ("dt=a%2Fb/f", "a%2Fb"),
            ("dt=a+b/f", "a+b"),
        ],
    )
    def test_does_not_decode_values(self, relative: str, value: str) -> None:
        layout = PartitionLayout((PartitionKey.hive("dt"),))

        assert layout.parse(relative).values == (value,)


class TestPartitionLayoutFileName:
    def test_rejects_a_directory_path_without_a_file_name(self) -> None:
        with pytest.raises(LayoutMismatch):
            HOURLY_ARRIVAL_LAYOUT.parse(HOURLY_ARRIVAL_DIRECTORY)

    def test_unpartitioned_layout_rejects_an_empty_path(self) -> None:
        with pytest.raises(LayoutMismatch):
            PartitionLayout(()).parse("")


POSITIONAL_LAYOUT = PartitionLayout((PartitionKey("dt", "{value}"),))
HIVE_LAYOUT = PartitionLayout((PartitionKey.hive("dt"),))
PERMISSIVE_LAYOUT = PartitionLayout((PartitionKey.hive("dt", pattern=r".*"),))


class TestPartitionLayoutRenderValidation:
    @pytest.mark.parametrize(
        "values",
        [
            ("26", "10", "27", "14"),
            ("2026", "1", "27", "14"),
            ("2026", "10", "27", "14x"),
            ("2026", "10", "27", "14\n"),
        ],
    )
    def test_rejects_values_that_do_not_match_the_key_pattern(
        self, values: tuple[str, ...]
    ) -> None:
        with pytest.raises(LayoutMismatch):
            HOURLY_ARRIVAL_LAYOUT.render(values)

    @pytest.mark.parametrize("layout", [POSITIONAL_LAYOUT, HIVE_LAYOUT])
    @pytest.mark.parametrize("value", ["a/b", "/", "a/", "/a"])
    def test_rejects_values_containing_a_slash(
        self, layout: PartitionLayout, value: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            layout.render((value,))

    def test_rejects_a_slash_even_when_the_key_pattern_allows_it(self) -> None:
        layout = PartitionLayout((PartitionKey.hive("dt", pattern=r".+"),))

        with pytest.raises(LayoutMismatch):
            layout.render(("a/b",))

    @pytest.mark.parametrize(
        "layout", [POSITIONAL_LAYOUT, HIVE_LAYOUT, PERMISSIVE_LAYOUT]
    )
    def test_rejects_empty_values(self, layout: PartitionLayout) -> None:
        with pytest.raises(LayoutMismatch):
            layout.render(("",))

    @pytest.mark.parametrize(
        "values", [(), ("2026", "10", "27"), ("2026", "10", "27", "14", "30")]
    )
    def test_rejects_a_wrong_number_of_values(self, values: tuple[str, ...]) -> None:
        with pytest.raises(LayoutMismatch):
            HOURLY_ARRIVAL_LAYOUT.render(values)

    def test_unpartitioned_layout_renders_an_empty_directory(self) -> None:
        assert PartitionLayout(()).render(()) == ""

    def test_unpartitioned_layout_rejects_any_value(self) -> None:
        with pytest.raises(LayoutMismatch):
            PartitionLayout(()).render(("x",))


arrival_values = st.tuples(
    st.from_regex(r"[0-9]{4}", fullmatch=True),
    st.from_regex(r"[0-9]{2}", fullmatch=True),
    st.from_regex(r"[0-9]{2}", fullmatch=True),
    st.from_regex(r"[0-9]{2}", fullmatch=True),
)
simple_values = st.from_regex(r"[A-Za-z0-9=-][A-Za-z0-9_=.-]{0,8}", fullmatch=True)
ARBITRARY_TEXT_LAYOUTS = [
    PartitionLayout((PartitionKey("a", "{value}"), PartitionKey("b", "{value}"))),
    PartitionLayout((PartitionKey.hive("a"), PartitionKey.hive("b", pattern=r".+"))),
    PartitionLayout(
        (
            PartitionKey.hive("a", pattern=r"\w+"),
            PartitionKey("b", "x{value}y", r"[a-z]*"),
        )
    ),
]


class TestPartitionLayoutRoundTrip:
    @given(arrival_values)
    def test_pattern_constrained_layout_parses_back_what_it_rendered(
        self, values: tuple[str, ...]
    ) -> None:
        directory = HOURLY_ARRIVAL_LAYOUT.render(values)

        parsed = HOURLY_ARRIVAL_LAYOUT.parse(directory + DATA_FILE_NAME)

        assert parsed.values == values
        assert parsed.directory == directory
        assert parsed.file_name == DATA_FILE_NAME

    @pytest.mark.parametrize("segment", ["{value}", "part={value}", "{value}.d"])
    @given(values=st.lists(simple_values, min_size=1, max_size=5).map(tuple))
    def test_value_layout_parses_back_what_it_rendered(
        self, segment: str, values: tuple[str, ...]
    ) -> None:
        layout = PartitionLayout(
            tuple(PartitionKey(f"key{index}", segment) for index in range(len(values)))
        )
        directory = layout.render(values)

        parsed = layout.parse(directory + DATA_FILE_NAME)

        assert parsed.values == values
        assert parsed.directory == directory
        assert parsed.file_name == DATA_FILE_NAME

    @pytest.mark.parametrize("layout", ARBITRARY_TEXT_LAYOUTS)
    @given(first=st.text(), second=st.text())
    def test_arbitrary_text_is_rejected_or_parses_back_unchanged(
        self, layout: PartitionLayout, first: str, second: str
    ) -> None:
        values = (first, second)
        try:
            directory = layout.render(values)
        except LayoutMismatch:
            return

        assert layout.parse(directory + DATA_FILE_NAME).values == values


class TestPartitionKeyHive:
    def test_lowercases_the_name_and_keeps_the_path_name_case(self) -> None:
        key = PartitionKey.hive("ArrivalYear")

        assert key.name == "arrivalyear"
        assert key.segment == "ArrivalYear={value}"

    def test_uses_an_explicit_path_name_for_the_segment(self) -> None:
        key = PartitionKey.hive("Year", path_name="yr")

        assert key.name == "year"
        assert key.segment == "yr={value}"

    def test_forwards_the_pattern_to_the_matcher(self) -> None:
        layout = PartitionLayout((PartitionKey.hive("dt", pattern=r"\d{2}"),))

        assert layout.parse("dt=12/f").values == ("12",)
        with pytest.raises(LayoutMismatch):
            layout.parse("dt=1/f")

    def test_matches_the_path_name_case_sensitively(self) -> None:
        layout = PartitionLayout((PartitionKey.hive("Year"),))

        assert layout.parse("Year=2026/f").values == ("2026",)
        with pytest.raises(LayoutMismatch):
            layout.parse("year=2026/f")


class TestPartitionKeyIdentity:
    def test_equal_keys_have_equal_hashes_and_collapse_in_sets(self) -> None:
        first = PartitionKey.hive("dt", pattern=r"\d+")
        second = PartitionKey.hive("dt", pattern=r"\d+")

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    def test_keys_with_different_patterns_are_different(self) -> None:
        digits = PartitionKey.hive("dt", pattern=r"\d+")
        words = PartitionKey.hive("dt", pattern=r"\w+")

        assert digits != words
        assert len({digits, words}) == 2


class TestPartitionSegmentLiterals:
    @pytest.mark.parametrize("template", ["v(1)={value}", "dt.{value}", "[{value}]"])
    @pytest.mark.parametrize(
        "value", ["a.b", "x+y", "(1)", "a|b", "[x]", "$", "^x", "a*b", "\\d", "{value}"]
    )
    def test_values_and_literals_with_metacharacters_round_trip(
        self, template: str, value: str
    ) -> None:
        layout = PartitionLayout((PartitionKey("key", template),))

        directory = layout.render((value,))
        parsed = layout.parse(directory + DATA_FILE_NAME)

        assert directory == template.replace("{value}", value) + "/"
        assert parsed.values == (value,)

    @pytest.mark.parametrize(
        ("template", "relative"),
        [
            ("dt.{value}", "dtx2026/f"),
            ("v(1)={value}", "v1=2026/f"),
            ("a+{value}", "aaa2026/f"),
            ("{value}$", "2026/f"),
            ("^{value}", "x2026/f"),
        ],
    )
    def test_literal_parts_are_not_interpreted_as_regular_expressions(
        self, template: str, relative: str
    ) -> None:
        layout = PartitionLayout((PartitionKey("key", template),))

        with pytest.raises(LayoutMismatch):
            layout.parse(relative)


class TestPartitionKeySegmentBoundaries:
    @pytest.mark.parametrize("segment", ["dt/{value}", "{value}/", "/{value}"])
    def test_rejects_templates_that_span_several_path_segments(
        self, segment: str
    ) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey("dt", segment)

    @pytest.mark.parametrize("pattern", [r"\d+)|(\w+", "a)(b"])
    def test_rejects_patterns_that_only_compile_by_closing_the_value_group(
        self, pattern: str
    ) -> None:
        with pytest.raises(PartitionKeyError):
            PartitionKey("dt", "dt={value}.d", pattern)

    @pytest.mark.parametrize("relative", ["1/2/f.parquet", "12/f.parquet"])
    def test_pattern_matching_a_slash_never_matches_a_path_segment(
        self, relative: str
    ) -> None:
        layout = PartitionLayout((PartitionKey("dt", "{value}", r"\d+/\d+"),))

        with pytest.raises(LayoutMismatch):
            layout.parse(relative)


class TestObjectClassificationSegments:
    @pytest.mark.parametrize(
        ("relative", "expected"),
        [
            ("a=1/b=2/", ObjectClassification.DIRECTORY_MARKER),
            ("a=1/_$folder$", ObjectClassification.HIDDEN),
            ("_$folder$", ObjectClassification.HIDDEN),
            ("a=1/x/.y/z.parquet", ObjectClassification.HIDDEN),
            ("a=1/x/_y/z.parquet", ObjectClassification.HIDDEN),
            ("dt=1.5/f.parquet", ObjectClassification.DATA),
            ("a=1/x.y/z.parquet", ObjectClassification.DATA),
            ("dt=_x/f.parquet", ObjectClassification.DATA),
            ("a=1/part$folder$", ObjectClassification.DATA),
            ("a=1/file.", ObjectClassification.DATA),
        ],
    )
    def test_classifies_by_segment_prefix_and_folder_suffix(
        self, relative: str, expected: ObjectClassification
    ) -> None:
        assert ObjectClassification.of(relative) is expected


YEAR_LAYOUT = PartitionLayout(
    (PartitionKey("arrivalyear", "arrivalYear={value}", r"\d{4}"),)
)
DIGITS_LAYOUT = PartitionLayout((PartitionKey.hive("dt", pattern=r"\d+"),))
WORD_LAYOUT = PartitionLayout((PartitionKey.hive("dt", pattern=r"\w+"),))
WHITESPACE_LAYOUT = PartitionLayout((PartitionKey.hive("dt", pattern=r"a\sb"),))
WORD_BOUNDARY_LAYOUT = PartitionLayout((PartitionKey.hive("dt", pattern=r"foo\b.*"),))
FULLWIDTH_YEAR = "\uff12\uff10\uff12\uff16"
ARABIC_INDIC_YEAR = "\u0662\u0660\u0662\u0666"
DEVANAGARI_YEAR = "\u0968\u0966\u0968\u096c"
MIXED_SCRIPT_YEAR = "202\u0666"
NON_ASCII_YEARS = [
    FULLWIDTH_YEAR,
    ARABIC_INDIC_YEAR,
    DEVANAGARI_YEAR,
    MIXED_SCRIPT_YEAR,
]
non_ascii_digit_strings = st.text(
    alphabet=st.characters(categories=["Nd"]), min_size=1
).filter(lambda value: not value.isascii())
non_ascii_word_strings = st.tuples(
    st.text(alphabet=st.characters(categories=["Nd"], max_codepoint=127)),
    st.characters(categories=["L", "N"], min_codepoint=128),
    st.text(alphabet=st.characters(categories=["Ll"], max_codepoint=127)),
).map("".join)


class TestPartitionPatternAsciiSemantics:
    def test_digit_class_accepts_ascii_digits(self) -> None:
        assert YEAR_LAYOUT.parse("arrivalYear=2026/x.parquet").values == ("2026",)
        assert YEAR_LAYOUT.render(("2026",)) == "arrivalYear=2026/"

    @pytest.mark.parametrize("year", NON_ASCII_YEARS)
    def test_digit_class_rejects_non_ascii_digits_when_parsing(self, year: str) -> None:
        with pytest.raises(LayoutMismatch):
            YEAR_LAYOUT.parse(f"arrivalYear={year}/x.parquet")

    @pytest.mark.parametrize("year", NON_ASCII_YEARS)
    def test_digit_class_rejects_non_ascii_digits_when_rendering(
        self, year: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            YEAR_LAYOUT.render((year,))

    @pytest.mark.parametrize("value", ["abc_1", "ABC", "_", "0"])
    def test_word_class_accepts_ascii_word_characters(self, value: str) -> None:
        directory = WORD_LAYOUT.render((value,))

        assert WORD_LAYOUT.parse(directory + DATA_FILE_NAME).values == (value,)
        assert directory == f"dt={value}/"

    @pytest.mark.parametrize("value", ["é", "日本", "abcé", "ß", FULLWIDTH_YEAR])
    def test_word_class_rejects_non_ascii_characters_when_parsing(
        self, value: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            WORD_LAYOUT.parse(f"dt={value}/x.parquet")

    @pytest.mark.parametrize("value", ["é", "日本", "abcé", "ß", FULLWIDTH_YEAR])
    def test_word_class_rejects_non_ascii_characters_when_rendering(
        self, value: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            WORD_LAYOUT.render((value,))

    @pytest.mark.parametrize("separator", [" ", "\t"])
    def test_whitespace_class_accepts_ascii_whitespace(self, separator: str) -> None:
        value = f"a{separator}b"

        assert WHITESPACE_LAYOUT.parse(f"dt={value}/f").values == (value,)
        assert WHITESPACE_LAYOUT.render((value,)) == f"dt={value}/"

    @pytest.mark.parametrize("separator", ["\u00a0", "\u2003", "\u3000"])
    def test_whitespace_class_rejects_non_ascii_whitespace(
        self, separator: str
    ) -> None:
        value = f"a{separator}b"

        with pytest.raises(LayoutMismatch):
            WHITESPACE_LAYOUT.parse(f"dt={value}/f")
        with pytest.raises(LayoutMismatch):
            WHITESPACE_LAYOUT.render((value,))

    @pytest.mark.parametrize("value", ["foo", "foo-1", "fooé", "foo日本"])
    def test_word_boundary_treats_non_ascii_characters_as_non_word(
        self, value: str
    ) -> None:
        assert WORD_BOUNDARY_LAYOUT.parse(f"dt={value}/f").values == (value,)
        assert WORD_BOUNDARY_LAYOUT.render((value,)) == f"dt={value}/"

    @pytest.mark.parametrize("value", ["foo1", "foo_", "fooa"])
    def test_word_boundary_rejects_ascii_word_characters_after_the_literal(
        self, value: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            WORD_BOUNDARY_LAYOUT.parse(f"dt={value}/f")

    @pytest.mark.parametrize("layout", [POSITIONAL_LAYOUT, HIVE_LAYOUT])
    @pytest.mark.parametrize("value", ["é", "日本", FULLWIDTH_YEAR, ARABIC_INDIC_YEAR])
    def test_key_without_pattern_accepts_any_non_ascii_value(
        self, layout: PartitionLayout, value: str
    ) -> None:
        directory = layout.render((value,))

        assert layout.parse(directory + DATA_FILE_NAME).values == (value,)

    @given(value=non_ascii_digit_strings)
    def test_digit_pattern_never_parses_non_ascii_digits(self, value: str) -> None:
        with pytest.raises(LayoutMismatch):
            DIGITS_LAYOUT.parse(f"dt={value}/x.parquet")

    @given(value=non_ascii_digit_strings)
    def test_digit_pattern_never_renders_non_ascii_digits(self, value: str) -> None:
        with pytest.raises(LayoutMismatch):
            DIGITS_LAYOUT.render((value,))

    @given(value=non_ascii_word_strings)
    def test_word_pattern_never_parses_non_ascii_letters_or_digits(
        self, value: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            WORD_LAYOUT.parse(f"dt={value}/x.parquet")

    @given(value=non_ascii_word_strings)
    def test_word_pattern_never_renders_non_ascii_letters_or_digits(
        self, value: str
    ) -> None:
        with pytest.raises(LayoutMismatch):
            WORD_LAYOUT.render((value,))
