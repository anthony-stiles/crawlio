import string

import pytest
from crawlio.domain.layout import (
    RESERVED_BUCKET_PREFIXES,
    RESERVED_BUCKET_SUFFIXES,
    BucketNameError,
    S3Location,
    is_valid_bucket_name,
)
from hypothesis import example, given
from hypothesis import strategies as st

LAKE_BUCKET = "example-lake"
AWS_RESERVED_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")
AWS_RESERVED_SUFFIXES = ("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")
DOT_NEXT_TO_HYPHEN = (".-", "-.")
LOWERCASE_ALPHANUMERIC = frozenset(string.ascii_lowercase + string.digits)
PERMITTED_CHARACTERS = LOWERCASE_ALPHANUMERIC | {".", "-"}


def affix_label(affix: str) -> str:
    return affix.strip("-.")


def reserved_prefix_name(prefix: str, length: int) -> str:
    return prefix + "a" * (length - len(prefix))


def reserved_suffix_name(suffix: str, length: int) -> str:
    return "a" * (length - len(suffix)) + suffix


RESERVED_AFFIX_BUCKETS = [
    pytest.param(
        reserved_prefix_name(prefix, length),
        id=f"prefix-{affix_label(prefix)}-in-{length}-characters",
    )
    for prefix in AWS_RESERVED_PREFIXES
    for length in (len(prefix) + 1, 63)
] + [
    pytest.param(
        reserved_suffix_name(suffix, length),
        id=f"suffix-{affix_label(suffix)}-in-{length}-characters",
    )
    for suffix in AWS_RESERVED_SUFFIXES
    for length in (len(suffix) + 1, 63)
]
RESERVED_AFFIX_LOOKALIKES = [
    pytest.param("xn-example-lake", id="xn-with-a-single-hyphen"),
    pytest.param("sthree.example-lake", id="sthree-followed-by-a-dot"),
    pytest.param("amzn-s3-demo", id="demo-marker-without-its-trailing-hyphen"),
    pytest.param("amzn-s3-demolake", id="demo-marker-glued-to-the-name"),
    pytest.param("example-lake-s3-alias", id="alias-with-an-extra-hyphen"),
    pytest.param("example-lakes3alias", id="alias-without-its-hyphen"),
    pytest.param("example-lake-ol-s3", id="object-lambda-with-a-single-hyphen"),
    pytest.param("example--ol-s3-lake", id="object-lambda-marker-in-the-middle"),
    pytest.param("example-lakemrap", id="mrap-without-its-dot"),
    pytest.param("example.mrap.lake", id="mrap-marker-in-the-middle"),
    pytest.param("mrap", id="mrap-alone"),
    pytest.param("example-lake-x-s3", id="directory-with-a-single-hyphen"),
    pytest.param("example--x-s3-lake", id="directory-marker-in-the-middle"),
    pytest.param("example-lake-table-s3", id="table-with-a-single-hyphen"),
    pytest.param("example--table-s3-lake", id="table-marker-in-the-middle"),
]
SHAPES_AT_THE_LONGEST_LENGTH = [
    pytest.param("a" * 63, id="letters"),
    pytest.param("1" * 63, id="digits-only"),
    pytest.param("a" + "-" * 61 + "a", id="hyphens-inside"),
    pytest.param("a." * 31 + "a", id="dotted"),
]
SHAPES_AT_THE_SHORTEST_LENGTH = [
    pytest.param("abc", id="letters"),
    pytest.param("123", id="digits-only"),
    pytest.param("a-a", id="hyphen-inside"),
    pytest.param("a.a", id="dot-inside"),
    pytest.param("1.1", id="digits-around-a-dot"),
]
ACCEPTED_BUCKETS = [
    pytest.param(LAKE_BUCKET, id="conventional"),
    pytest.param("abc", id="shortest"),
    pytest.param("a" * 63, id="longest"),
    pytest.param("example.lake.bucket", id="dotted"),
    pytest.param("123", id="digits-only"),
    pytest.param("example-lake-111122223333-us-west-2-an", id="account-regional"),
]
REJECTED_LENGTHS = [
    pytest.param(1, id="one-character"),
    pytest.param(2, id="two-characters"),
    pytest.param(64, id="sixty-four-characters"),
    pytest.param(65, id="sixty-five-characters"),
    pytest.param(100, id="one-hundred-characters"),
    pytest.param(255, id="legacy-maximum-of-255-characters"),
    pytest.param(256, id="beyond-the-legacy-maximum"),
]
SHAPES_ONE_PAST_THE_LONGEST_LENGTH = [
    pytest.param("a" * 64, id="letters"),
    pytest.param("1" * 64, id="digits-only"),
    pytest.param("a" + "-" * 62 + "a", id="hyphens-inside"),
    pytest.param("a." * 31 + "ab", id="dotted"),
]
DISALLOWED_ASCII_CHARACTERS = [
    pytest.param(character, id=f"U+{ord(character):04X}")
    for character in map(chr, range(128))
    if character not in PERMITTED_CHARACTERS
]
NON_ASCII_LOOKALIKES = [
    pytest.param("\uff45xample-lake", id="fullwidth-letter"),
    pytest.param("example-lak\u0435", id="cyrillic-letter"),
    pytest.param("exämple-lake", id="accented-letter"),
    pytest.param("example-lake٣", id="arabic-indic-digit"),
    pytest.param("example\u2010lake", id="unicode-hyphen"),
    pytest.param("example\u2024lake", id="one-dot-leader"),
    pytest.param("日本語-lake", id="cjk"),
    pytest.param("example-lake😀", id="emoji"),
]
SURROUNDING_WHITESPACE = [
    pytest.param("example-lake\n", id="trailing-line-feed"),
    pytest.param("\nexample-lake", id="leading-line-feed"),
    pytest.param("example-lake ", id="trailing-space"),
    pytest.param(" example-lake", id="leading-space"),
    pytest.param("example lake", id="inner-space"),
    pytest.param("example-lake\x00", id="trailing-nul"),
]
BAD_EDGES = [
    pytest.param("---", id="only-hyphens"),
    pytest.param("...", id="only-dots"),
    pytest.param("a-.", id="ends-with-a-dot-after-a-hyphen"),
    pytest.param(".-a", id="starts-with-a-dot-and-a-hyphen"),
    pytest.param("-abc", id="three-letters-after-a-hyphen"),
    pytest.param(".abc", id="three-letters-after-a-dot"),
    pytest.param("abc-", id="three-letters-before-a-hyphen"),
    pytest.param("abc.", id="three-letters-before-a-dot"),
]
DOT_NEXT_TO_HYPHEN_BUCKETS = [
    pytest.param("my-.bucket", id="hyphen-then-dot"),
    pytest.param("my.-bucket", id="dot-then-hyphen"),
    pytest.param("a-.b", id="shortest-hyphen-then-dot"),
    pytest.param("a.-b", id="shortest-dot-then-hyphen"),
    pytest.param("a.-.b", id="dot-hyphen-dot"),
    pytest.param("a-.-b", id="hyphen-dot-hyphen"),
    pytest.param("a-.bcdef", id="pair-near-the-start"),
    pytest.param("abcdef.-g", id="pair-near-the-end"),
    pytest.param("ab-.cd.-ef-.gh", id="several-pairs"),
    pytest.param("a--.b", id="hyphen-run-before-a-dot"),
    pytest.param("a.--b", id="dot-before-a-hyphen-run"),
    pytest.param("example.lake-.bucket", id="pair-after-a-single-dot"),
    pytest.param(
        "a" * 30 + "-." + "b" * 31, id="hyphen-then-dot-at-the-longest-length"
    ),
    pytest.param(
        "a" * 30 + ".-" + "b" * 31, id="dot-then-hyphen-at-the-longest-length"
    ),
]
DOT_AND_HYPHEN_APART_BUCKETS = [
    pytest.param("a.b-c", id="dot-then-hyphen-with-a-letter-between"),
    pytest.param("a-b.c", id="hyphen-then-dot-with-a-letter-between"),
    pytest.param("a.b", id="single-dot"),
    pytest.param("a--b", id="shortest-hyphen-run"),
    pytest.param("a---b", id="hyphen-run-of-three"),
    pytest.param("my--bucket", id="hyphen-run-inside"),
    pytest.param("a-b.c-d.e", id="alternating-dots-and-hyphens"),
    pytest.param("example.lake-bucket", id="dotted-and-hyphenated"),
]
ADJACENT_DOTS_BESIDE_A_HYPHEN_BUCKETS = [
    pytest.param("a-..b", id="hyphen-before-adjacent-dots"),
    pytest.param("a..-b", id="hyphen-after-adjacent-dots"),
    pytest.param("a-..-b", id="hyphens-around-adjacent-dots"),
]
URI_SHAPED_BUCKETS = [
    pytest.param("example-lake?versionId=1", id="query-string"),
    pytest.param("example-lake#section", id="fragment"),
    pytest.param("example-lake:8080", id="port"),
    pytest.param("user@example-lake", id="user-info"),
    pytest.param("example-lake*", id="wildcard"),
    pytest.param("example-lake%2Fkey", id="percent-escape"),
]
IPV4_SHAPED_BUCKETS = [
    pytest.param("192.168.5.4", id="private-address"),
    pytest.param("1.2.3.4", id="shortest-address"),
    pytest.param("0.0.0.0", id="zeros"),
    pytest.param("255.255.255.255", id="longest-address"),
    pytest.param("010.001.001.001", id="leading-zeros"),
    pytest.param("999.999.999.999", id="out-of-range-groups"),
]
NOT_IPV4_SHAPED_BUCKETS = [
    pytest.param("192.168.5", id="three-groups"),
    pytest.param("192.168.5.4.3", id="five-groups"),
    pytest.param("192.168.5.four", id="letters-in-the-last-group"),
    pytest.param("192.168.5.4-lake", id="text-after-the-address"),
    pytest.param("lake.192.168.5.4", id="text-before-the-address"),
    pytest.param("192-168-5-4", id="hyphen-separated"),
    pytest.param("192.168.5.4000", id="four-digit-group"),
]
ACCOUNT_REGIONAL_BUCKETS = [
    pytest.param("example-lake-111122223333-us-west-2-an", id="us-west-2"),
    pytest.param("example-lake-012345678910-ap-southeast-2-an", id="ap-southeast-2"),
    pytest.param("example-lake-111122223333-eu-central-1-an", id="eu-central-1"),
]
LEGACY_BUCKETS = [
    pytest.param("EXAMPLE-LAKE", id="all-uppercase"),
    pytest.param("exampleLake", id="camel-case"),
    pytest.param("example-LAKE-2018", id="uppercase-in-the-middle"),
    pytest.param("Example.Lake.Bucket", id="uppercase-and-dots"),
    pytest.param("example_lake", id="underscore-in-the-middle"),
    pytest.param("_example-lake", id="leading-underscore"),
    pytest.param("example-lake_", id="trailing-underscore"),
    pytest.param("example_lake_2018_archive", id="several-underscores"),
    pytest.param("Example_Lake_Legacy", id="uppercase-and-underscores"),
    pytest.param("a" * 64, id="sixty-four-characters"),
    pytest.param("example-lake-" + "a" * 87, id="one-hundred-characters"),
    pytest.param("a" * 255, id="legacy-maximum-of-255-characters"),
]
KEY_PREFIXES_THAT_BREAK_BUCKET_RULES = [
    pytest.param("Upper_Case/", id="uppercase-and-underscore"),
    pytest.param("a/", id="shorter-than-a-bucket-name"),
    pytest.param("a..b/", id="adjacent-dots"),
    pytest.param("a-.b/", id="hyphen-then-dot"),
    pytest.param("a.-b/", id="dot-then-hyphen"),
    pytest.param("-leading-hyphen/", id="leading-hyphen"),
    pytest.param(".hidden/", id="leading-dot"),
    pytest.param("trailing-hyphen-/", id="trailing-hyphen"),
    pytest.param("192.168.5.4/", id="ipv4-shaped"),
    pytest.param("xn--reserved/", id="reserved-prefix"),
    pytest.param("lake-s3alias/", id="reserved-suffix"),
    pytest.param("with space/", id="space"),
    pytest.param("ünï/日本語/", id="unicode"),
    pytest.param("/", id="a-single-slash"),
    pytest.param("a" * 300 + "/", id="three-hundred-characters"),
]
NAME_FRAGMENTS = (
    *AWS_RESERVED_PREFIXES,
    *AWS_RESERVED_SUFFIXES,
    "ab",
    "7",
    ".",
    "..",
    "-",
    *DOT_NEXT_TO_HYPHEN,
    "_",
    "Q",
    "é",
    "1.2.3.4",
    "255",
    "a" * 20,
)
well_formed_names = st.from_regex(r"[a-z0-9][a-z0-9.-]{1,62}[a-z0-9]", fullmatch=True)
affix_free_labels = st.from_regex(r"[b-m][b-m0-9]{0,14}", fullmatch=True)
candidate_bucket_names = st.one_of(
    st.lists(st.sampled_from(NAME_FRAGMENTS), max_size=10).map("".join),
    st.text(alphabet="ab1.-_X", max_size=70),
    well_formed_names,
    st.builds("{}{}".format, st.sampled_from(AWS_RESERVED_PREFIXES), well_formed_names),
    st.builds("{}{}".format, well_formed_names, st.sampled_from(AWS_RESERVED_SUFFIXES)),
)


def is_dotted_quad(bucket: str) -> bool:
    groups = bucket.split(".")

    return len(groups) == 4 and all(
        group.isascii() and group.isdecimal() and len(group) <= 3 for group in groups
    )


def meets_current_s3_rules(bucket: str) -> bool:
    return (
        3 <= len(bucket) <= 63
        and set(bucket) <= PERMITTED_CHARACTERS
        and bucket[0] in LOWERCASE_ALPHANUMERIC
        and bucket[-1] in LOWERCASE_ALPHANUMERIC
        and ".." not in bucket
        and not any(pair in bucket for pair in DOT_NEXT_TO_HYPHEN)
        and not is_dotted_quad(bucket)
        and not bucket.startswith(AWS_RESERVED_PREFIXES)
        and not bucket.endswith(AWS_RESERVED_SUFFIXES)
    )


def builds_location(bucket: str) -> bool:
    try:
        S3Location(bucket, "")
    except BucketNameError:
        return False

    return True


class TestReservedBucketAffixes:
    def test_reserves_exactly_the_current_aws_prefixes(self) -> None:
        assert sorted(RESERVED_BUCKET_PREFIXES) == sorted(AWS_RESERVED_PREFIXES)

    def test_reserves_exactly_the_current_aws_suffixes(self) -> None:
        assert sorted(RESERVED_BUCKET_SUFFIXES) == sorted(AWS_RESERVED_SUFFIXES)

    @pytest.mark.parametrize("bucket", RESERVED_AFFIX_BUCKETS)
    def test_rejects_a_reserved_affix_at_any_otherwise_valid_length(
        self, bucket: str
    ) -> None:
        assert not is_valid_bucket_name(bucket)
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", RESERVED_AFFIX_BUCKETS)
    def test_parse_rejects_a_reserved_affix_with_or_without_a_key_prefix(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}")

    def test_rejects_the_legacy_sthree_configurator_prefix(self) -> None:
        assert not is_valid_bucket_name("sthree-configurator")

    @pytest.mark.parametrize("bucket", RESERVED_AFFIX_LOOKALIKES)
    def test_accepts_names_that_only_resemble_a_reserved_affix(
        self, bucket: str
    ) -> None:
        location = S3Location.parse(f"s3://{bucket}/lake/t/")

        assert location == S3Location(bucket, "lake/t/")


class TestBucketNameLengths:
    @pytest.mark.parametrize("bucket", SHAPES_AT_THE_SHORTEST_LENGTH)
    def test_accepts_three_characters_of_any_permitted_shape(self, bucket: str) -> None:
        assert len(bucket) == 3
        assert S3Location.parse(f"s3://{bucket}/lake/t/").bucket == bucket

    @pytest.mark.parametrize("bucket", SHAPES_AT_THE_LONGEST_LENGTH)
    def test_accepts_sixty_three_characters_of_any_permitted_shape(
        self, bucket: str
    ) -> None:
        assert len(bucket) == 63
        assert S3Location.parse(f"s3://{bucket}/lake/t/").bucket == bucket

    @pytest.mark.parametrize("bucket", SHAPES_ONE_PAST_THE_LONGEST_LENGTH)
    def test_rejects_sixty_four_characters_of_any_permitted_shape(
        self, bucket: str
    ) -> None:
        assert len(bucket) == 64
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")

    @pytest.mark.parametrize("length", REJECTED_LENGTHS)
    def test_rejects_names_outside_three_to_sixty_three_characters(
        self, length: int
    ) -> None:
        bucket = "a" * length

        assert not is_valid_bucket_name(bucket)
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    def test_rejects_an_empty_name(self) -> None:
        assert not is_valid_bucket_name("")


class TestBucketNameCharacters:
    def test_accepts_every_lowercase_letter_digit_dot_and_hyphen(self) -> None:
        bucket = "abcdefghijklmnopqrstuvwxyz.0123456789-az"

        assert S3Location.parse(f"s3://{bucket}/lake/t/").bucket == bucket

    @pytest.mark.parametrize("character", DISALLOWED_ASCII_CHARACTERS)
    @pytest.mark.parametrize(
        "template",
        [
            pytest.param("{}example-lake", id="at-the-start"),
            pytest.param("example{}lake", id="in-the-middle"),
            pytest.param("example-lake{}", id="at-the-end"),
        ],
    )
    def test_rejects_every_ascii_character_outside_the_permitted_set(
        self, character: str, template: str
    ) -> None:
        bucket = template.format(character)

        assert not is_valid_bucket_name(bucket)
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", NON_ASCII_LOOKALIKES)
    def test_rejects_non_ascii_characters_that_resemble_permitted_ones(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", SURROUNDING_WHITESPACE)
    def test_rejects_whitespace_and_control_characters_around_a_valid_name(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", BAD_EDGES)
    def test_rejects_names_that_do_not_begin_and_end_with_a_letter_or_digit(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", URI_SHAPED_BUCKETS)
    def test_parse_rejects_uri_syntax_left_inside_the_bucket_segment(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")

    @pytest.mark.parametrize(
        "bucket",
        [
            pytest.param("example..lake", id="two-dots"),
            pytest.param("example...lake", id="three-dots"),
            pytest.param("a..b", id="shortest-with-two-dots"),
            pytest.param("example.lake..bucket", id="dots-after-a-single-dot"),
        ],
    )
    def test_rejects_adjacent_dots_anywhere_in_the_name(self, bucket: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")


class TestBucketNamesWithADotNextToAHyphen:
    @pytest.mark.parametrize("bucket", DOT_NEXT_TO_HYPHEN_BUCKETS)
    def test_rejects_a_dot_directly_next_to_a_hyphen(self, bucket: str) -> None:
        assert not is_valid_bucket_name(bucket)

    @pytest.mark.parametrize("bucket", DOT_NEXT_TO_HYPHEN_BUCKETS)
    def test_constructor_rejects_the_name_and_names_the_bucket(
        self, bucket: str
    ) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location(bucket, "lake/t/")

        assert bucket in str(error.value)

    @pytest.mark.parametrize("bucket", DOT_NEXT_TO_HYPHEN_BUCKETS)
    @pytest.mark.parametrize(
        "uri_template",
        [
            pytest.param("s3://{}/lake/t/", id="with-a-key-prefix"),
            pytest.param("s3://{}/", id="at-the-bucket-root"),
            pytest.param("s3://{}", id="without-a-slash"),
        ],
    )
    def test_parse_rejects_the_name_and_names_the_bucket(
        self, bucket: str, uri_template: str
    ) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location.parse(uri_template.format(bucket))

        assert bucket in str(error.value)

    @pytest.mark.parametrize("bucket", DOT_AND_HYPHEN_APART_BUCKETS)
    def test_accepts_a_dot_and_a_hyphen_that_do_not_touch(self, bucket: str) -> None:
        location = S3Location.parse(f"s3://{bucket}/lake/t/")

        assert is_valid_bucket_name(bucket)
        assert location == S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", ADJACENT_DOTS_BESIDE_A_HYPHEN_BUCKETS)
    def test_still_rejects_adjacent_dots_beside_a_hyphen(self, bucket: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")

    @given(affix_free_labels, st.sampled_from(DOT_NEXT_TO_HYPHEN), affix_free_labels)
    def test_rejects_any_two_labels_joined_by_a_dot_next_to_a_hyphen(
        self, left: str, pair: str, right: str
    ) -> None:
        bucket = left + pair + right

        assert not is_valid_bucket_name(bucket)
        assert not builds_location(bucket)

    @given(
        st.lists(affix_free_labels, min_size=2, max_size=3),
        st.sampled_from((".", "-", "--")),
    )
    def test_accepts_labels_joined_by_a_lone_dot_or_a_hyphen_run(
        self, labels: list[str], separator: str
    ) -> None:
        bucket = separator.join(labels)

        assert is_valid_bucket_name(bucket)
        assert builds_location(bucket)


class TestBucketNameIpAddresses:
    @pytest.mark.parametrize("bucket", IPV4_SHAPED_BUCKETS)
    def test_rejects_names_formatted_as_an_ipv4_address(self, bucket: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")

    @pytest.mark.parametrize("bucket", NOT_IPV4_SHAPED_BUCKETS)
    def test_accepts_names_that_only_resemble_an_ipv4_address(
        self, bucket: str
    ) -> None:
        location = S3Location.parse(f"s3://{bucket}/lake/t/")

        assert location == S3Location(bucket, "lake/t/")


class TestAccountRegionalNamespaceBucketNames:
    @pytest.mark.parametrize("bucket", ACCOUNT_REGIONAL_BUCKETS)
    def test_accepts_buckets_named_for_the_account_regional_namespace(
        self, bucket: str
    ) -> None:
        location = S3Location.parse(f"s3://{bucket}/lake/t/")

        assert location == S3Location(bucket, "lake/t/")


class TestLegacyBucketNames:
    @pytest.mark.parametrize("bucket", LEGACY_BUCKETS)
    def test_constructor_rejects_legacy_names(self, bucket: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location(bucket, "lake/t/")

    @pytest.mark.parametrize("bucket", LEGACY_BUCKETS)
    def test_parse_rejects_legacy_names_with_a_key_prefix(self, bucket: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/lake/t/")

    @pytest.mark.parametrize("bucket", LEGACY_BUCKETS)
    def test_parse_rejects_legacy_names_at_the_bucket_root(self, bucket: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}/")
        with pytest.raises(BucketNameError):
            S3Location.parse(f"s3://{bucket}")

    @pytest.mark.parametrize("bucket", LEGACY_BUCKETS)
    def test_constructor_error_names_the_legacy_bucket(self, bucket: str) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location(bucket, "lake/t/")

        assert bucket in str(error.value)

    @pytest.mark.parametrize("bucket", LEGACY_BUCKETS)
    def test_parse_error_names_the_legacy_bucket(self, bucket: str) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location.parse(f"s3://{bucket}/lake/t/")

        assert bucket in str(error.value)

    @pytest.mark.parametrize(
        "bucket", [*IPV4_SHAPED_BUCKETS, *RESERVED_AFFIX_BUCKETS, *URI_SHAPED_BUCKETS]
    )
    def test_error_names_the_bucket_for_every_other_rule_too(self, bucket: str) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location.parse(f"s3://{bucket}/lake/t/")

        assert bucket in str(error.value)

    def test_error_names_the_bucket_and_not_the_key_prefix(self) -> None:
        with pytest.raises(BucketNameError) as error:
            S3Location.parse("s3://Example_Lake/inventory/2026/")

        assert "Example_Lake" in str(error.value)
        assert "inventory" not in str(error.value)


class TestBucketRootLocations:
    @pytest.mark.parametrize("bucket", ACCEPTED_BUCKETS)
    def test_a_trailing_slash_marks_the_bucket_root(self, bucket: str) -> None:
        location = S3Location.parse(f"s3://{bucket}/")

        assert location == S3Location(bucket, "")
        assert location.uri == f"s3://{bucket}/"

    @pytest.mark.parametrize("bucket", ACCEPTED_BUCKETS)
    def test_the_bucket_root_is_the_same_with_and_without_a_trailing_slash(
        self, bucket: str
    ) -> None:
        assert S3Location.parse(f"s3://{bucket}/") == S3Location.parse(f"s3://{bucket}")

    @pytest.mark.parametrize("bucket", ACCEPTED_BUCKETS)
    def test_the_bucket_root_contains_every_key_of_its_bucket(
        self, bucket: str
    ) -> None:
        location = S3Location.parse(f"s3://{bucket}/")

        assert location.contains(bucket, "a=1/f.parquet")
        assert not location.contains("example-other", "a=1/f.parquet")

    @pytest.mark.parametrize(
        "uri",
        [
            pytest.param("s3://Example-Lake/", id="uppercase-with-a-slash"),
            pytest.param("s3://Example-Lake", id="uppercase-without-a-slash"),
            pytest.param("s3://example_lake/", id="underscore-with-a-slash"),
            pytest.param("s3://ab/", id="two-characters-with-a-slash"),
            pytest.param("s3://example-lake--x-s3/", id="reserved-suffix"),
        ],
    )
    def test_rejects_an_invalid_bucket_at_the_bucket_root(self, uri: str) -> None:
        with pytest.raises(BucketNameError):
            S3Location.parse(uri)


class TestKeyPrefixesAreNotBucketNames:
    @pytest.mark.parametrize("prefix", KEY_PREFIXES_THAT_BREAK_BUCKET_RULES)
    def test_parse_accepts_prefixes_that_would_be_invalid_bucket_names(
        self, prefix: str
    ) -> None:
        location = S3Location.parse(f"s3://{LAKE_BUCKET}/{prefix}")

        assert location == S3Location(LAKE_BUCKET, prefix)
        assert location.uri == f"s3://{LAKE_BUCKET}/{prefix}"

    @pytest.mark.parametrize("prefix", KEY_PREFIXES_THAT_BREAK_BUCKET_RULES)
    def test_constructor_accepts_prefixes_that_would_be_invalid_bucket_names(
        self, prefix: str
    ) -> None:
        location = S3Location(LAKE_BUCKET, prefix)

        assert location.bucket == LAKE_BUCKET
        assert location.prefix == prefix


class TestBucketNamesAgainstTheCurrentAwsRules:
    @given(candidate_bucket_names)
    @example("1.2.3.4")
    @example("a" * 63)
    @example("a" * 64)
    @example("xn--ab")
    @example("ab-s3alias")
    @example("my-.bucket")
    @example("my.-bucket")
    @example("")
    def test_is_valid_bucket_name_agrees_with_the_published_rules(
        self, bucket: str
    ) -> None:
        assert is_valid_bucket_name(bucket) == meets_current_s3_rules(bucket)

    @given(candidate_bucket_names.filter(bool))
    @example("a" * 63)
    @example("a" * 64)
    @example("xn--ab")
    @example("my-.bucket")
    @example("my.-bucket")
    def test_s3_location_accepts_exactly_the_names_the_published_rules_allow(
        self, bucket: str
    ) -> None:
        assert builds_location(bucket) == meets_current_s3_rules(bucket)
