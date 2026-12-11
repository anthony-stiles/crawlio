import base64
import hashlib
import string
from collections.abc import Hashable
from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import reduce
from itertools import permutations

import pytest
from _pytest.mark import ParameterSet
from crawlio.domain import identity
from crawlio.domain.identity import (
    ChecksumType,
    IdentityError,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    PartitionRef,
    Sequencer,
    TableRef,
    WriteEvidence,
)
from hypothesis import given
from hypothesis import strategies as st


def sha256_text_of(content: bytes) -> str:
    return base64.b64encode(hashlib.sha256(content).digest()).decode()


def base64_text_of_size(size: int) -> str:
    return base64.b64encode(bytes(size)).decode()


def digest_text_ending_with(last_character: str) -> str:
    return "A" * 42 + last_character + "="


def equals(first: object, second: object) -> bool:
    return first == second


BUCKET = "example-lake"
DATA_KEY = "lake/inventory/year=2026/month=10/part-0.parquet"
OTHER_DATA_KEY = "lake/inventory/year=2026/month=10/part-1.parquet"
OBJECT_KEY = ObjectKey(BUCKET, DATA_KEY)
OTHER_OBJECT_KEY = ObjectKey(BUCKET, OTHER_DATA_KEY)
INVENTORY = TableRef("example_db", "inventory")
IDENTIFIER = st.from_regex(r"[A-Za-z0-9_]{1,20}", fullmatch=True)
ETAG = st.from_regex(r"[a-f0-9]{8,32}(-[0-9]{1,3})?", fullmatch=True)
PARTITION_VALUE = st.from_regex(r"[a-z0-9=_-]{1,12}", fullmatch=True)
SEQUENCER_VALUE = st.from_regex(r"[0-9A-F]{18,36}", fullmatch=True)
VERSION_ID_VALUE = st.from_regex(r"[A-Za-z0-9._-]{1,40}", fullmatch=True).filter(
    lambda text: text != "null"
)
SEQUENCER = "0055AED6DCD90281E5"
LATER_SEQUENCER = "0055AED6DCD90281E6"
VERSION_ID = "3sL4kqtJlcpXroDTDmJ.Ee6g8Zq"
OTHER_VERSION_ID = "9xT2mWqPzLrNvB8cYdFhJ.Ka7Ue"
BLANKS = ["", " ", "\t\n"]
NORMALISED_SEQUENCER = "000000000000000055AED6DCD90281E5"
FIRST_AT = datetime(2026, 10, 27, 19, 5, tzinfo=UTC)
LATER_AT = FIRST_AT + timedelta(seconds=1)
NEW_YORK_WINTER = timezone(timedelta(hours=-5))
UTC_PLUS_FIVE = timezone(timedelta(hours=5))
ZONES = [UTC, NEW_YORK_WINTER, UTC_PLUS_FIVE]
ZONE_IDS = ["utc", "behind-utc", "ahead-of-utc"]
AWARE_MOMENTS = st.datetimes(
    min_value=datetime(2000, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=st.sampled_from(ZONES),
)
SEQUENCER_A = Sequencer("0055AED6DCD90281E4")
SEQUENCER_B = Sequencer(SEQUENCER)
SEQUENCER_C = Sequencer(LATER_SEQUENCER)
MOMENT_A = FIRST_AT - timedelta(seconds=1)
MOMENT_B = FIRST_AT
MOMENT_C = LATER_AT


def sequenced(sequencer: Sequencer) -> WriteEvidence:
    return WriteEvidence(sequencer=sequencer)


def timed(last_modified: datetime) -> WriteEvidence:
    return WriteEvidence(last_modified=last_modified)


def sequenced_at(sequencer: Sequencer, last_modified: datetime) -> WriteEvidence:
    return WriteEvidence(sequencer, last_modified)


EVIDENCE_OF_EVERY_SHAPE = [
    *(sequenced(sequencer) for sequencer in (SEQUENCER_A, SEQUENCER_B, SEQUENCER_C)),
    *(
        timed(moment.astimezone(zone))
        for moment, zone in zip((MOMENT_A, MOMENT_B, MOMENT_C), ZONES, strict=True)
    ),
    *(
        sequenced_at(sequencer, moment)
        for sequencer in (SEQUENCER_A, SEQUENCER_B, SEQUENCER_C)
        for moment in (MOMENT_A, MOMENT_B, MOMENT_C)
    ),
]
ANY_EVIDENCE = st.sampled_from(EVIDENCE_OF_EVERY_SHAPE)
EVIDENCE_WITH_A_SEQUENCER = st.sampled_from(
    [evidence for evidence in EVIDENCE_OF_EVERY_SHAPE if evidence.sequencer is not None]
)
EVIDENCE_WITHOUT_A_SEQUENCER = st.sampled_from(
    [evidence for evidence in EVIDENCE_OF_EVERY_SHAPE if evidence.sequencer is None]
)
PAIRS_BOTH_OR_NEITHER_HOLDING_A_SEQUENCER = st.one_of(
    st.tuples(EVIDENCE_WITH_A_SEQUENCER, EVIDENCE_WITH_A_SEQUENCER),
    st.tuples(EVIDENCE_WITHOUT_A_SEQUENCER, EVIDENCE_WITHOUT_A_SEQUENCER),
)
OLDER_AND_NEWER_WRITES_REPLACING_THE_HELD_EVIDENCE = [
    pytest.param(
        sequenced(SEQUENCER_A),
        sequenced(SEQUENCER_B),
        id="sequencers-alone-are-ordered-by-sequencer",
    ),
    pytest.param(
        timed(MOMENT_A),
        timed(MOMENT_B),
        id="last-modified-times-alone-are-ordered-by-time",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_A, MOMENT_A),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        id="sequencers-and-times-that-agree",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_A, MOMENT_C),
        sequenced_at(SEQUENCER_B, MOMENT_A),
        id="the-sequencer-decides-over-a-later-last-modified-on-the-older-write",
    ),
    pytest.param(
        sequenced(SEQUENCER_A),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        id="a-sequencer-alone-before-a-sequencer-and-time",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_A, MOMENT_C),
        sequenced(SEQUENCER_B),
        id="a-sequencer-and-time-before-a-sequencer-alone",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_B, MOMENT_A),
        timed(MOMENT_B),
        id="a-sequencer-and-time-before-a-later-time-alone",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_C, MOMENT_A),
        timed(MOMENT_C),
        id="a-later-time-alone-beats-the-highest-sequencer-before-it",
    ),
]
A_TIME_ALONE_BEFORE_A_SEQUENCER_AND_LATER_TIME = pytest.param(
    timed(MOMENT_A),
    sequenced_at(SEQUENCER_B, MOMENT_B),
    id="a-time-alone-before-a-sequencer-and-later-time",
)
OLDER_AND_NEWER_WRITES = [
    *OLDER_AND_NEWER_WRITES_REPLACING_THE_HELD_EVIDENCE,
    A_TIME_ALONE_BEFORE_A_SEQUENCER_AND_LATER_TIME,
]
THE_SAME_WRITE_SEEN_TWICE = [
    pytest.param(
        sequenced(SEQUENCER_B),
        sequenced(SEQUENCER_B),
        sequenced(SEQUENCER_B),
        id="the-same-sequencer-alone",
    ),
    pytest.param(
        timed(MOMENT_B),
        timed(MOMENT_B),
        timed(MOMENT_B),
        id="the-same-time-alone",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_B, MOMENT_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        id="the-same-sequencer-and-time",
    ),
    pytest.param(
        sequenced(SEQUENCER_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        id="a-time-fills-the-time-a-sequencer-alone-lacks",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_B, MOMENT_B),
        sequenced(SEQUENCER_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        id="a-sequencer-alone-leaves-the-time-it-lacks",
    ),
    pytest.param(
        timed(MOMENT_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        timed(MOMENT_B),
        id="a-time-alone-and-the-same-write-seen-with-a-sequencer",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_B, MOMENT_B),
        timed(MOMENT_B),
        sequenced_at(SEQUENCER_B, MOMENT_B),
        id="a-time-alone-leaves-the-sequencer-it-lacks",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_B, MOMENT_A),
        sequenced_at(SEQUENCER_B, MOMENT_C),
        sequenced_at(SEQUENCER_B, MOMENT_C),
        id="equal-sequencers-keep-the-later-time-of-the-seen-evidence",
    ),
    pytest.param(
        sequenced_at(SEQUENCER_B, MOMENT_C),
        sequenced_at(SEQUENCER_B, MOMENT_A),
        sequenced_at(SEQUENCER_B, MOMENT_C),
        id="equal-sequencers-keep-the-later-time-of-the-held-evidence",
    ),
]
INCOMPARABLE_MOMENTS = [
    pytest.param(MOMENT_A, id="earlier"),
    pytest.param(MOMENT_B, id="equal"),
    pytest.param(MOMENT_C, id="later"),
]
DELIVERIES_OF_ONE_WRITE = {
    "the-reconcile": timed(MOMENT_B),
    "the-notification": sequenced_at(SEQUENCER_B, MOMENT_B),
    "the-sequencer-alone": sequenced(SEQUENCER_B),
}
TIME_ALONE_MARKS_MEETING_A_SEQUENCED_WRITE = [
    pytest.param(
        timed(MOMENT_B),
        sequenced_at(SEQUENCER_C, MOMENT_A),
        timed(MOMENT_B),
        id="an-older-write",
    ),
    pytest.param(
        timed(MOMENT_B),
        sequenced_at(SEQUENCER_C, MOMENT_B),
        timed(MOMENT_B),
        id="the-same-write",
    ),
    pytest.param(
        timed(MOMENT_B),
        sequenced_at(SEQUENCER_C, MOMENT_C),
        timed(MOMENT_C),
        id="a-newer-write",
    ),
    pytest.param(
        timed(MOMENT_B),
        sequenced(SEQUENCER_C),
        timed(MOMENT_B),
        id="a-sequencer-alone",
    ),
]


def ordered_deliveries(names: tuple[str, ...]) -> ParameterSet:
    return pytest.param(
        [DELIVERIES_OF_ONE_WRITE[name] for name in names], id="-then-".join(names)
    )


ORDERS_OF_ONE_WRITE_STARTING_WITH_THE_RECONCILE = [
    ordered_deliveries(names)
    for names in permutations(DELIVERIES_OF_ONE_WRITE)
    if names[0] == "the-reconcile"
]
ORDERS_OF_ONE_WRITE_STARTING_WITH_A_SEQUENCER = [
    ordered_deliveries(names)
    for names in permutations(DELIVERIES_OF_ONE_WRITE)
    if names[0] != "the-reconcile"
]

SHA256_TEXT = sha256_text_of(b"inventory part-0")
OTHER_SHA256_TEXT = sha256_text_of(b"inventory part-1")
HEX_DIGEST = hashlib.sha256(b"inventory part-0").hexdigest()
CHECKSUM = ObjectChecksum(SHA256_TEXT, ChecksumType.FULL_OBJECT)
OTHER_CHECKSUM = ObjectChecksum(OTHER_SHA256_TEXT, ChecksumType.FULL_OBJECT)
COMPOSITE_CHECKSUM = ObjectChecksum(f"{SHA256_TEXT}-3", ChecksumType.COMPOSITE)

NON_BASE64_TEXTS = [
    pytest.param("not a checksum", id="words"),
    pytest.param("!" + SHA256_TEXT[1:], id="exclamation-mark-in-place-of-a-digit"),
    pytest.param("*" + SHA256_TEXT[1:], id="asterisk-in-place-of-a-digit"),
    pytest.param(f"sha256:{SHA256_TEXT}", id="algorithm-prefix"),
    pytest.param("=" * 44, id="padding-only"),
    pytest.param("-3", id="part-count-only"),
]
WRONG_LENGTH_TEXTS = [
    pytest.param(SHA256_TEXT.rstrip("="), id="unpadded"),
    pytest.param(SHA256_TEXT[:-2] + "=", id="one-character-short"),
    pytest.param(SHA256_TEXT[:-1] + "A=", id="one-character-long"),
    pytest.param(base64_text_of_size(16), id="sixteen-byte-digest"),
    pytest.param(base64_text_of_size(31), id="thirty-one-byte-digest"),
    pytest.param(base64_text_of_size(33), id="thirty-three-byte-digest"),
    pytest.param(base64_text_of_size(48), id="forty-eight-byte-digest"),
    pytest.param(base64_text_of_size(64), id="sixty-four-byte-digest"),
    pytest.param(HEX_DIGEST, id="hex-digest"),
]
WHITESPACE_TEXTS = [
    pytest.param(f" {SHA256_TEXT}", id="leading-space"),
    pytest.param(f"{SHA256_TEXT} ", id="trailing-space"),
    pytest.param(f"{SHA256_TEXT}\n", id="trailing-newline"),
    pytest.param(f"{SHA256_TEXT[:20]} {SHA256_TEXT[20:]}", id="inner-space"),
    pytest.param(f"{SHA256_TEXT[:20]}\n{SHA256_TEXT[20:]}", id="inner-newline"),
]
BAD_DIGEST_TEXTS = [
    *NON_BASE64_TEXTS,
    *WRONG_LENGTH_TEXTS,
    *WHITESPACE_TEXTS,
    pytest.param(digest_text_ending_with("B"), id="non-zero-padding-bits"),
]
BAD_PART_COUNT_SUFFIXES = [
    pytest.param("-0", id="zero"),
    pytest.param("-x", id="letter"),
    pytest.param("-", id="missing"),
    pytest.param("--3", id="double-dash"),
    pytest.param("-3-4", id="two-counts"),
    pytest.param("-+3", id="plus-sign"),
    pytest.param("-3_0", id="underscore"),
    pytest.param("-3.0", id="decimal"),
    pytest.param("- 3", id="space-before"),
    pytest.param("-3 ", id="space-after"),
    pytest.param("-\uff13", id="full-width-digit"),
    pytest.param("3", id="no-dash"),
]
LEADING_ZERO_PART_COUNTS = ["-00", "-01", "-03", "-010"]
COMPOSITE_WHITESPACE_TEXTS = [
    pytest.param(f"{SHA256_TEXT}-3\n", id="newline-after-the-part-count"),
    pytest.param(f"{SHA256_TEXT}\n-3", id="newline-before-the-dash"),
    pytest.param(f"{SHA256_TEXT} -3", id="space-before-the-dash"),
    pytest.param(f"\n{SHA256_TEXT}-3", id="newline-before-the-digest"),
    pytest.param(f"{SHA256_TEXT[:20]}\n{SHA256_TEXT[20:]}-3", id="newline-inside"),
]
FULL_OBJECT_PART_COUNTS = ["-1", "-3", "-10000"]
BASE64_ALPHABET = string.ascii_letters + string.digits + "+/"
CANONICAL_LAST_CHARACTERS = "AEIMQUYcgkosw048"
NON_CANONICAL_LAST_CHARACTERS = [
    character
    for character in BASE64_ALPHABET
    if character not in CANONICAL_LAST_CHARACTERS
]
FOREIGN_DIGEST_CHARACTERS = [
    pytest.param("-", id="url-safe-minus"),
    pytest.param("_", id="url-safe-underscore"),
    pytest.param(".", id="dot"),
    pytest.param("\u00e9", id="accented-letter"),
    pytest.param("\u0663", id="arabic-indic-digit"),
    pytest.param("\uff10", id="full-width-digit"),
]
VERSIONS = st.builds(
    ObjectVersion,
    key=st.sampled_from([OBJECT_KEY, OTHER_OBJECT_KEY]),
    size=st.integers(min_value=0, max_value=2),
    etag=st.sampled_from(["abc123", "def456"]),
    sequencer=st.none() | st.sampled_from([SEQUENCER, LATER_SEQUENCER]),
    version_id=st.none() | st.sampled_from([VERSION_ID, OTHER_VERSION_ID, "null"]),
    checksum=st.none()
    | st.sampled_from([CHECKSUM, OTHER_CHECKSUM, COMPOSITE_CHECKSUM]),
)
TYPED_PREFIXES = ["v:", "s:sha256:", "e:"]
COMPOSITE_PART_COUNTS = [1, 2, 3, 10, 10000]


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def version(
    etag: str = "abc123",
    sequencer: str | None = None,
    version_id: str | None = None,
    checksum: ObjectChecksum | None = None,
    size: int = 1024,
    key: ObjectKey = OBJECT_KEY,
) -> ObjectVersion:
    return ObjectVersion(key, size, etag, sequencer, version_id, checksum)


def partition(
    keys: tuple[str, ...] = ("year", "month"),
    values: tuple[str, ...] = ("2026", "10"),
) -> PartitionRef:
    return PartitionRef(INVENTORY, keys, values)


def modified_version(
    last_modified: datetime | None,
    version_id: str | None = None,
    checksum: ObjectChecksum | None = None,
) -> ObjectVersion:
    return ObjectVersion(
        OBJECT_KEY,
        1024,
        "abc123",
        version_id=version_id,
        checksum=checksum,
        last_modified=last_modified,
    )


def hex_text(number: int, is_upper: bool, width: int) -> str:
    letter_case = "X" if is_upper else "x"

    return format(number, f"0{width}{letter_case}")


class ZoneWithoutOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


NAIVE_TIMESTAMPS = [
    pytest.param(datetime(2026, 10, 27, 19, 5), id="no-zone"),
    pytest.param(
        datetime(2026, 10, 27, 19, 5, tzinfo=ZoneWithoutOffset()),
        id="zone-without-offset",
    ),
]
UNNORMALISABLE_TIMESTAMPS = [
    pytest.param(
        datetime(9999, 12, 31, 23, 59, tzinfo=NEW_YORK_WINTER),
        id="past-the-latest-utc-time",
    ),
    pytest.param(
        datetime(1, 1, 1, tzinfo=UTC_PLUS_FIVE),
        id="before-the-earliest-utc-time",
    ),
]
EXTREME_UTC_TIMESTAMPS = [
    pytest.param(datetime.max.replace(tzinfo=UTC), id="latest"),
    pytest.param(datetime.min.replace(tzinfo=UTC), id="earliest"),
]
SEQUENCER_NUMBERS = st.deferred(
    lambda: st.integers(min_value=0, max_value=16**identity.SEQUENCER_WIDTH - 1)
)
HEX_TEXTS = st.builds(
    hex_text, SEQUENCER_NUMBERS, st.booleans(), st.integers(min_value=1, max_value=40)
)
OVERLONG_HEX_TEXTS = st.from_regex(
    r"0{0,5}[1-9A-Fa-f][0-9A-Fa-f]{32,40}", fullmatch=True
)
NON_HEX_TEXTS = st.text(min_size=1).filter(
    lambda text: not set(text) <= set(string.hexdigits)
)
NORMALISED_TEXTS = [
    pytest.param("55AED6", "0" * 26 + "55AED6", id="upper-case"),
    pytest.param("55aed6", "0" * 26 + "55AED6", id="lower-case"),
    pytest.param("55aEd6", "0" * 26 + "55AED6", id="mixed-case"),
    pytest.param("0055AED6", "0" * 26 + "55AED6", id="leading-zeros"),
    pytest.param("0055aed6", "0" * 26 + "55AED6", id="leading-zeros-and-lower-case"),
    pytest.param(SEQUENCER, NORMALISED_SEQUENCER, id="s3-sequencer"),
    pytest.param("F", "0" * 31 + "F", id="single-digit"),
    pytest.param("0", "0" * 32, id="zero"),
    pytest.param("0000", "0" * 32, id="zeros-only"),
    pytest.param("F" * 32, "F" * 32, id="full-width"),
    pytest.param("0" * 40 + "1", "0" * 31 + "1", id="leading-zeros-beyond-the-width"),
    pytest.param("0" * 40, "0" * 32, id="zeros-only-beyond-the-width"),
]
ORDERED_SEQUENCER_PAIRS = [
    pytest.param("0F0", "FF", id="more-digits-with-a-leading-zero"),
    pytest.param("f", "10", id="fewer-raw-digits-and-a-smaller-value"),
    pytest.param("ff", "100", id="fewer-raw-digits-at-a-carry"),
    pytest.param("9", "A", id="digit-before-letter"),
    pytest.param("a", "B", id="lower-case-before-upper-case"),
    pytest.param("A", "b", id="upper-case-before-lower-case"),
    pytest.param("0", "1", id="zero-before-one"),
    pytest.param("0" * 40 + "1", "2", id="leading-zeros-beyond-the-width"),
    pytest.param(SEQUENCER, LATER_SEQUENCER, id="consecutive-s3-sequencers"),
    pytest.param("F" * 31 + "E", "F" * 32, id="full-width"),
]
EQUAL_SEQUENCER_PAIRS = [
    pytest.param("55AED6", "0055aed6", id="case-and-leading-zeros"),
    pytest.param("55aed6", "55AED6", id="case"),
    pytest.param("0", "00000", id="zero"),
    pytest.param("1", "0" * 40 + "1", id="leading-zeros-beyond-the-width"),
    pytest.param(SEQUENCER, NORMALISED_SEQUENCER, id="s3-sequencer"),
]
DIFFERENT_SEQUENCER_PAIRS = [
    pytest.param("55AED6", "55AED7", id="last-digit"),
    pytest.param("1", "10", id="trailing-zero"),
    pytest.param("0", "1", id="zero-and-one"),
    pytest.param(SEQUENCER, LATER_SEQUENCER, id="consecutive-s3-sequencers"),
]
NON_HEX_SEQUENCERS = [
    pytest.param("G", id="letter-past-f"),
    pytest.param("55AEG6", id="letter-past-f-inside"),
    pytest.param("0x55AED6", id="hex-prefix"),
    pytest.param("-55AED6", id="minus-sign"),
    pytest.param("+55AED6", id="plus-sign"),
    pytest.param("55_AED6", id="underscore"),
    pytest.param("55.AED6", id="dot"),
    pytest.param("55AED6!", id="punctuation"),
    pytest.param("\u00e9", id="accented-letter"),
    pytest.param("\u0663", id="arabic-indic-digit"),
    pytest.param("\uff10", id="full-width-digit"),
    pytest.param("\uff21", id="full-width-letter"),
]
WHITESPACE_SEQUENCERS = [
    pytest.param(" 55AED6", id="leading-space"),
    pytest.param("55AED6 ", id="trailing-space"),
    pytest.param("55AED6\n", id="trailing-newline"),
    pytest.param("\t55AED6", id="leading-tab"),
    pytest.param("55 AED6", id="inner-space"),
    pytest.param("55\nAED6", id="inner-newline"),
    pytest.param("\u00a055AED6", id="non-breaking-space"),
]
REPEATABLE_GENERATIONS = [
    pytest.param(None, None, id="etag"),
    pytest.param(None, CHECKSUM, id="sha256"),
    pytest.param(None, COMPOSITE_CHECKSUM, id="composite-sha256"),
    pytest.param("null", None, id="etag-with-null-version-id"),
    pytest.param("null", CHECKSUM, id="sha256-with-null-version-id"),
]
UNREPEATABLE_GENERATIONS = [
    pytest.param(VERSION_ID, None, id="version-id"),
    pytest.param(VERSION_ID, CHECKSUM, id="version-id-with-sha256"),
    pytest.param(OTHER_VERSION_ID, COMPOSITE_CHECKSUM, id="version-id-with-composite"),
]
ALL_GENERATIONS = [*REPEATABLE_GENERATIONS, *UNREPEATABLE_GENERATIONS]


EQUAL_PAIRS = [
    pytest.param(INVENTORY, TableRef("Example_DB", "Inventory"), id="table-ref"),
    pytest.param(OBJECT_KEY, ObjectKey(BUCKET, DATA_KEY), id="object-key"),
    pytest.param(version(), version('"abc123"'), id="object-version"),
    pytest.param(
        version(sequencer=SEQUENCER),
        version(),
        id="object-version-with-and-without-sequencer",
    ),
    pytest.param(
        version(sequencer=SEQUENCER),
        version(sequencer=LATER_SEQUENCER),
        id="object-version-with-different-sequencers",
    ),
    pytest.param(
        version(size=1),
        version(size=2),
        id="object-version-with-different-sizes",
    ),
    pytest.param(
        version(version_id=VERSION_ID),
        version(version_id=VERSION_ID),
        id="object-version-with-version-id",
    ),
    pytest.param(
        version(version_id=VERSION_ID, size=1, sequencer=SEQUENCER),
        version(version_id=VERSION_ID, size=2, sequencer=LATER_SEQUENCER),
        id="object-version-with-version-id-and-different-size-and-sequencer",
    ),
    pytest.param(
        version(version_id=VERSION_ID),
        version(version_id=VERSION_ID, checksum=CHECKSUM),
        id="object-version-with-version-id-with-and-without-checksum",
    ),
    pytest.param(
        version(version_id=VERSION_ID, checksum=CHECKSUM),
        version(version_id=VERSION_ID, checksum=OTHER_CHECKSUM),
        id="object-version-with-version-id-and-different-checksums",
    ),
    pytest.param(
        version(version_id="null"),
        version(),
        id="object-version-with-null-version-id",
    ),
    pytest.param(
        version(checksum=CHECKSUM, sequencer=SEQUENCER),
        version(checksum=CHECKSUM, size=1),
        id="object-version-with-checksum",
    ),
    pytest.param(
        version("abc123", checksum=CHECKSUM),
        version("def456", checksum=CHECKSUM),
        id="object-version-with-same-checksum-and-different-etags",
    ),
    pytest.param(
        version(checksum=COMPOSITE_CHECKSUM),
        version(checksum=COMPOSITE_CHECKSUM, sequencer=SEQUENCER),
        id="object-version-with-composite-checksum",
    ),
    pytest.param(
        CHECKSUM,
        ObjectChecksum(SHA256_TEXT, ChecksumType.FULL_OBJECT),
        id="object-checksum",
    ),
    pytest.param(partition(), partition(), id="partition-ref"),
]

IMMUTABLE_FIELDS = [
    pytest.param(INVENTORY, "name", id="table-ref"),
    pytest.param(OBJECT_KEY, "key", id="object-key"),
    pytest.param(version(), "etag", id="object-version"),
    pytest.param(version(), "version_id", id="object-version-version-id"),
    pytest.param(version(), "checksum", id="object-version-checksum"),
    pytest.param(CHECKSUM, "sha256", id="object-checksum"),
    pytest.param(partition(), "values", id="partition-ref"),
]


class TestTableRef:
    def test_exposes_database_and_name(self) -> None:
        ref = TableRef("example_db", "inventory")

        assert ref.database == "example_db"
        assert ref.name == "inventory"

    def test_lowercases_both_parts(self) -> None:
        ref = TableRef("Example_DB", "Inventory")

        assert ref == TableRef("example_db", "inventory")
        assert ref.database == "example_db"
        assert ref.name == "inventory"

    def test_qualified_name_joins_database_and_name_with_a_dot(self) -> None:
        ref = TableRef("Example_DB", "Inventory")

        assert ref.qualified_name == "example_db.inventory"

    def test_tables_differ_by_database_and_by_name(self) -> None:
        ref = TableRef("example_db", "inventory")

        assert ref != TableRef("other_db", "inventory")
        assert ref != TableRef("example_db", "rates")

    @pytest.mark.parametrize(
        ("database", "name"),
        [
            ("", "inventory"),
            (" ", "inventory"),
            ("\t\n", "inventory"),
            ("example_db", ""),
            ("example_db", " "),
            ("example_db", "\t\n"),
            ("", ""),
        ],
    )
    def test_rejects_blank_parts(self, database: str, name: str) -> None:
        with pytest.raises(IdentityError):
            TableRef(database, name)

    @pytest.mark.parametrize(
        ("database", "name"),
        [
            ("example.db", "inventory"),
            (".example_db", "inventory"),
            ("example_db", "inven.tory"),
            ("example_db", "inventory."),
            (".", "inventory"),
            ("example_db", "."),
        ],
    )
    def test_rejects_parts_containing_a_dot(self, database: str, name: str) -> None:
        with pytest.raises(IdentityError):
            TableRef(database, name)


class TestTableRefParse:
    def test_parses_database_and_name(self) -> None:
        assert TableRef.parse("example_db.inventory") == TableRef(
            "example_db", "inventory"
        )

    def test_lowercases_parsed_parts(self) -> None:
        parsed = TableRef.parse("Example_DB.Inventory")

        assert parsed.database == "example_db"
        assert parsed.name == "inventory"

    @pytest.mark.parametrize(
        "text",
        [
            "",
            " ",
            "inventory",
            "a.b.c",
            "example_db.inventory.",
            ".inventory",
            "example_db.",
            ".",
            "..",
            " .inventory",
            "example_db. ",
        ],
    )
    def test_rejects_text_that_is_not_exactly_database_dot_name(
        self, text: str
    ) -> None:
        with pytest.raises(IdentityError):
            TableRef.parse(text)

    @given(database=IDENTIFIER, name=IDENTIFIER)
    def test_round_trips_through_the_qualified_name(
        self, database: str, name: str
    ) -> None:
        ref = TableRef(database, name)

        assert TableRef.parse(ref.qualified_name) == ref


class TestObjectKey:
    def test_exposes_bucket_and_key(self) -> None:
        assert OBJECT_KEY.bucket == BUCKET
        assert OBJECT_KEY.key == DATA_KEY

    def test_uri_is_the_s3_location_of_the_object(self) -> None:
        key = ObjectKey("example-lake", "lake/inventory/year=2026/part-0.parquet")

        assert key.uri == "s3://example-lake/lake/inventory/year=2026/part-0.parquet"

    def test_uri_keeps_the_key_verbatim_without_url_encoding(self) -> None:
        key = ObjectKey("example-lake", "lake/inventory/part 0+1 %41.parquet")

        assert key.uri == "s3://example-lake/lake/inventory/part 0+1 %41.parquet"

    def test_keeps_the_key_case_verbatim(self) -> None:
        key = ObjectKey("example-lake", "Lake/Inventory/Part-0.parquet")

        assert key.key == "Lake/Inventory/Part-0.parquet"
        assert key != ObjectKey("example-lake", "lake/inventory/part-0.parquet")

    def test_keys_differ_by_bucket_and_by_key(self) -> None:
        key = ObjectKey(BUCKET, DATA_KEY)

        assert key != ObjectKey("other-lake", DATA_KEY)
        assert key != ObjectKey(BUCKET, "lake/rates/part-0.parquet")

    @pytest.mark.parametrize(
        ("bucket", "key"),
        [
            ("", DATA_KEY),
            (" ", DATA_KEY),
            ("\t\n", DATA_KEY),
            (BUCKET, ""),
            (BUCKET, " "),
            (BUCKET, "\t\n"),
            ("", ""),
        ],
    )
    def test_rejects_blank_bucket_or_key(self, bucket: str, key: str) -> None:
        with pytest.raises(IdentityError):
            ObjectKey(bucket, key)

    @pytest.mark.parametrize(
        "bucket", ["example-lake/lake", "/example-lake", "example-lake/"]
    )
    def test_rejects_a_bucket_containing_a_slash(self, bucket: str) -> None:
        with pytest.raises(IdentityError):
            ObjectKey(bucket, DATA_KEY)


class TestChecksumType:
    @pytest.mark.parametrize(
        ("member", "text"),
        [
            (ChecksumType.FULL_OBJECT, "FULL_OBJECT"),
            (ChecksumType.COMPOSITE, "COMPOSITE"),
        ],
    )
    def test_serialises_to_the_s3_checksum_type_names(
        self, member: ChecksumType, text: str
    ) -> None:
        assert str(member) == text
        assert member.value == text
        assert ChecksumType(text) is member

    def test_is_a_closed_set_of_two(self) -> None:
        assert len(ChecksumType) == 2


class TestObjectChecksum:
    def test_exposes_the_sha256_text_and_the_checksum_type(self) -> None:
        assert CHECKSUM.sha256 == SHA256_TEXT
        assert CHECKSUM.checksum_type is ChecksumType.FULL_OBJECT

    def test_accepts_a_composite_checksum_and_keeps_its_part_count(self) -> None:
        assert COMPOSITE_CHECKSUM.sha256 == f"{SHA256_TEXT}-3"
        assert COMPOSITE_CHECKSUM.checksum_type is ChecksumType.COMPOSITE

    @pytest.mark.parametrize("part_count", ["1", "3", "10", "10000"])
    def test_accepts_any_positive_part_count_after_the_digest(
        self, part_count: str
    ) -> None:
        text = f"{SHA256_TEXT}-{part_count}"

        composite = ObjectChecksum(text, ChecksumType.COMPOSITE)

        assert composite.sha256 == text

    @given(st.binary(min_size=32, max_size=32))
    def test_keeps_the_base64_of_any_sha256_digest_verbatim(
        self, digest: bytes
    ) -> None:
        text = base64.b64encode(digest).decode()

        assert ObjectChecksum(text, ChecksumType.FULL_OBJECT).sha256 == text

    @given(st.binary(min_size=32, max_size=32), st.integers(1, 1_000_000))
    def test_keeps_any_digest_with_any_part_count_verbatim(
        self, digest: bytes, part_count: int
    ) -> None:
        text = f"{base64.b64encode(digest).decode()}-{part_count}"

        assert ObjectChecksum(text, ChecksumType.COMPOSITE).sha256 == text

    @pytest.mark.parametrize("text", BLANKS)
    def test_rejects_blank_text(self, text: str) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.FULL_OBJECT)

    @pytest.mark.parametrize("text", NON_BASE64_TEXTS)
    def test_rejects_text_that_is_not_base64(self, text: str) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.FULL_OBJECT)

    @pytest.mark.parametrize("text", WRONG_LENGTH_TEXTS)
    def test_rejects_base64_that_is_not_a_sha256_digest(self, text: str) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.FULL_OBJECT)

    @given(st.binary(max_size=96).filter(lambda raw: len(raw) != 32))
    def test_rejects_the_base64_of_anything_but_32_bytes(self, raw: bytes) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(base64.b64encode(raw).decode(), ChecksumType.FULL_OBJECT)

    @pytest.mark.parametrize("text", WHITESPACE_TEXTS)
    def test_rejects_whitespace_instead_of_trimming_it(self, text: str) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.FULL_OBJECT)

    @pytest.mark.parametrize("suffix", BAD_PART_COUNT_SUFFIXES)
    def test_rejects_a_part_count_that_is_not_a_positive_integer(
        self, suffix: str
    ) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(f"{SHA256_TEXT}{suffix}", ChecksumType.COMPOSITE)

    def test_checksums_differ_by_digest(self) -> None:
        assert CHECKSUM != OTHER_CHECKSUM
        assert CHECKSUM != COMPOSITE_CHECKSUM

    @pytest.mark.parametrize("suffix", FULL_OBJECT_PART_COUNTS)
    def test_rejects_a_part_count_on_a_full_object_checksum(self, suffix: str) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(f"{SHA256_TEXT}{suffix}", ChecksumType.FULL_OBJECT)

    def test_rejects_a_composite_checksum_without_a_part_count(self) -> None:
        with pytest.raises(IdentityError, match="needs a part count"):
            ObjectChecksum(SHA256_TEXT, ChecksumType.COMPOSITE)

    @given(st.binary(min_size=32, max_size=32))
    def test_accepts_a_digest_without_a_part_count_only_as_a_full_object_checksum(
        self, digest: bytes
    ) -> None:
        text = base64.b64encode(digest).decode()

        assert ObjectChecksum(text, ChecksumType.FULL_OBJECT).sha256 == text
        with pytest.raises(IdentityError, match="needs a part count"):
            ObjectChecksum(text, ChecksumType.COMPOSITE)

    @pytest.mark.parametrize("last_character", list(CANONICAL_LAST_CHARACTERS))
    def test_accepts_every_last_digit_whose_padding_bits_are_zero(
        self, last_character: str
    ) -> None:
        text = digest_text_ending_with(last_character)

        assert ObjectChecksum(text, ChecksumType.FULL_OBJECT).sha256 == text

    @pytest.mark.parametrize("last_character", NON_CANONICAL_LAST_CHARACTERS)
    def test_rejects_a_last_digit_with_non_zero_padding_bits(
        self, last_character: str
    ) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(
                digest_text_ending_with(last_character), ChecksumType.FULL_OBJECT
            )

    @pytest.mark.parametrize("part_count", ["1", "3"])
    def test_rejects_non_zero_padding_bits_before_a_part_count(
        self, part_count: str
    ) -> None:
        text = f"{digest_text_ending_with('B')}-{part_count}"

        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.COMPOSITE)

    @pytest.mark.parametrize("text", BAD_DIGEST_TEXTS)
    def test_reports_a_bad_digest_before_a_missing_part_count(self, text: str) -> None:
        with pytest.raises(IdentityError, match="canonical base64"):
            ObjectChecksum(text, ChecksumType.COMPOSITE)

    def test_reports_a_trailing_separator_as_a_malformed_part_count(self) -> None:
        with pytest.raises(IdentityError, match="positive integer"):
            ObjectChecksum(f"{SHA256_TEXT}-", ChecksumType.COMPOSITE)

    def test_rejects_a_trailing_separator_on_a_full_object_checksum(self) -> None:
        with pytest.raises(IdentityError, match="carries a part count"):
            ObjectChecksum(f"{SHA256_TEXT}-", ChecksumType.FULL_OBJECT)

    def test_rejects_turning_a_full_object_checksum_into_a_composite_one(self) -> None:
        with pytest.raises(IdentityError, match="needs a part count"):
            replace(CHECKSUM, checksum_type=ChecksumType.COMPOSITE)

    def test_rejects_dropping_the_part_count_of_a_composite_checksum(self) -> None:
        with pytest.raises(IdentityError, match="needs a part count"):
            replace(COMPOSITE_CHECKSUM, sha256=SHA256_TEXT)

    @pytest.mark.parametrize("part_count", LEADING_ZERO_PART_COUNTS)
    def test_rejects_a_part_count_with_leading_zeros(self, part_count: str) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(f"{SHA256_TEXT}{part_count}", ChecksumType.COMPOSITE)

    @pytest.mark.parametrize("text", COMPOSITE_WHITESPACE_TEXTS)
    def test_rejects_whitespace_around_the_digest_and_the_part_count(
        self, text: str
    ) -> None:
        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.COMPOSITE)

    @pytest.mark.parametrize("character", FOREIGN_DIGEST_CHARACTERS)
    def test_rejects_characters_outside_the_standard_base64_alphabet(
        self, character: str
    ) -> None:
        text = SHA256_TEXT[:10] + character + SHA256_TEXT[11:]

        with pytest.raises(IdentityError):
            ObjectChecksum(text, ChecksumType.FULL_OBJECT)


class TestSequencerWidth:
    def test_is_thirty_two_hex_digits(self) -> None:
        assert identity.SEQUENCER_WIDTH == 32

    @given(HEX_TEXTS)
    def test_every_sequencer_value_is_exactly_that_wide(self, text: str) -> None:
        assert len(identity.Sequencer(text).value) == identity.SEQUENCER_WIDTH

    def test_accepts_exactly_that_many_significant_digits(self) -> None:
        text = "1" * identity.SEQUENCER_WIDTH

        assert identity.Sequencer(text).value == text

    def test_rejects_one_significant_digit_more(self) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer("1" * (identity.SEQUENCER_WIDTH + 1))

    def test_does_not_count_leading_zeros_as_significant_digits(self) -> None:
        text = "0" * 100 + "1" * identity.SEQUENCER_WIDTH

        assert identity.Sequencer(text).value == "1" * identity.SEQUENCER_WIDTH

    def test_counts_every_digit_after_the_leading_zeros(self) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer("0" * 5 + "1" * (identity.SEQUENCER_WIDTH + 1))

    def test_counts_zeros_after_the_first_significant_digit(self) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer("1" + "0" * identity.SEQUENCER_WIDTH)


class TestSequencerNormalisation:
    @pytest.mark.parametrize(("text", "expected"), NORMALISED_TEXTS)
    def test_upper_cases_strips_leading_zeros_and_pads_to_the_width(
        self, text: str, expected: str
    ) -> None:
        assert identity.Sequencer(text).value == expected

    @given(HEX_TEXTS)
    def test_keeps_the_numeric_value_of_the_text(self, text: str) -> None:
        recorded = identity.Sequencer(text)

        assert int(recorded.value, 16) == int(text, 16)
        assert recorded.value == recorded.value.upper()

    @given(HEX_TEXTS)
    def test_normalising_a_normalised_value_changes_nothing(self, text: str) -> None:
        recorded = identity.Sequencer(text)

        assert identity.Sequencer(recorded.value).value == recorded.value


class TestSequencerOrdering:
    @pytest.mark.parametrize(("lower", "higher"), ORDERED_SEQUENCER_PAIRS)
    def test_orders_by_numeric_value_not_by_raw_text(
        self, lower: str, higher: str
    ) -> None:
        assert identity.Sequencer(lower) < identity.Sequencer(higher)
        assert identity.Sequencer(higher) > identity.Sequencer(lower)
        assert identity.Sequencer(lower) != identity.Sequencer(higher)

    def test_a_longer_raw_text_with_leading_zeros_is_smaller(self) -> None:
        assert identity.Sequencer("FF") > identity.Sequencer("0F0")

    @pytest.mark.parametrize(("first", "second"), EQUAL_SEQUENCER_PAIRS)
    def test_equal_sequencers_are_neither_smaller_nor_larger(
        self, first: str, second: str
    ) -> None:
        assert not identity.Sequencer(first) < identity.Sequencer(second)
        assert not identity.Sequencer(first) > identity.Sequencer(second)
        assert identity.Sequencer(first) <= identity.Sequencer(second)
        assert identity.Sequencer(first) >= identity.Sequencer(second)

    @given(HEX_TEXTS, HEX_TEXTS)
    def test_the_normalised_order_is_the_numeric_order_of_the_hex_value(
        self, first: str, second: str
    ) -> None:
        first_sequencer = identity.Sequencer(first)
        second_sequencer = identity.Sequencer(second)

        assert (first_sequencer < second_sequencer) == (
            int(first, 16) < int(second, 16)
        )
        assert (first_sequencer == second_sequencer) == (
            int(first, 16) == int(second, 16)
        )
        assert (first_sequencer > second_sequencer) == (
            int(first, 16) > int(second, 16)
        )

    @given(st.lists(HEX_TEXTS, max_size=8))
    def test_sorting_sequencers_sorts_their_numeric_values(
        self, texts: list[str]
    ) -> None:
        ordered = sorted(texts, key=identity.Sequencer)

        assert [int(text, 16) for text in ordered] == sorted(
            int(text, 16) for text in texts
        )


class TestSequencerValueSemantics:
    @pytest.mark.parametrize(("first", "second"), EQUAL_SEQUENCER_PAIRS)
    def test_sequencers_of_one_value_are_equal_and_hash_equal(
        self, first: str, second: str
    ) -> None:
        assert identity.Sequencer(first) == identity.Sequencer(second)
        assert hash(identity.Sequencer(first)) == hash(identity.Sequencer(second))

    @pytest.mark.parametrize(("first", "second"), EQUAL_SEQUENCER_PAIRS)
    def test_sequencers_of_one_value_share_a_set_member_and_a_dict_slot(
        self, first: str, second: str
    ) -> None:
        assert len({identity.Sequencer(first), identity.Sequencer(second)}) == 1
        assert {identity.Sequencer(first): "recorded"}[
            identity.Sequencer(second)
        ] == "recorded"

    @pytest.mark.parametrize(("first", "second"), DIFFERENT_SEQUENCER_PAIRS)
    def test_sequencers_of_different_values_differ(
        self, first: str, second: str
    ) -> None:
        assert identity.Sequencer(first) != identity.Sequencer(second)
        assert len({identity.Sequencer(first), identity.Sequencer(second)}) == 2

    @given(
        SEQUENCER_NUMBERS, st.integers(min_value=1, max_value=40), st.integers(1, 40)
    )
    def test_any_two_renderings_of_one_number_are_equal_and_hash_equal(
        self, number: int, lower_case_width: int, upper_case_width: int
    ) -> None:
        lower_case = identity.Sequencer(hex_text(number, False, lower_case_width))
        upper_case = identity.Sequencer(hex_text(number, True, upper_case_width))

        assert lower_case == upper_case
        assert hash(lower_case) == hash(upper_case)

    def test_is_never_equal_to_something_that_is_not_a_sequencer(self) -> None:
        recorded = identity.Sequencer(SEQUENCER)

        assert not equals(recorded, SEQUENCER)
        assert not equals(recorded, NORMALISED_SEQUENCER)
        assert not equals(recorded, int(SEQUENCER, 16))
        assert not equals(recorded, None)

    def test_cannot_be_modified(self) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(identity.Sequencer(SEQUENCER), "value", "1")

    def test_carries_no_instance_dictionary(self) -> None:
        assert not hasattr(identity.Sequencer(SEQUENCER), "__dict__")


class TestSequencerValidation:
    @pytest.mark.parametrize("text", BLANKS)
    def test_rejects_blank_text(self, text: str) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer(text)

    @pytest.mark.parametrize("text", NON_HEX_SEQUENCERS)
    def test_rejects_characters_that_are_not_hex_digits(self, text: str) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer(text)

    @pytest.mark.parametrize("text", WHITESPACE_SEQUENCERS)
    def test_rejects_whitespace_around_and_inside_the_digits(self, text: str) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer(text)

    @given(NON_HEX_TEXTS)
    def test_rejects_any_text_with_a_character_that_is_not_a_hex_digit(
        self, text: str
    ) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer(text)

    @given(OVERLONG_HEX_TEXTS)
    def test_rejects_any_text_with_too_many_significant_digits(self, text: str) -> None:
        with pytest.raises(IdentityError):
            identity.Sequencer(text)


class TestObjectVersion:
    def test_exposes_key_size_etag_and_sequencer(self) -> None:
        recorded = ObjectVersion(OBJECT_KEY, 1024, "abc123", "0055AED6DCD90281E5")

        assert recorded.key == OBJECT_KEY
        assert recorded.size == 1024
        assert recorded.etag == "abc123"
        assert recorded.sequencer == "0055AED6DCD90281E5"

    def test_exposes_the_version_id_and_the_checksum(self) -> None:
        recorded = ObjectVersion(
            OBJECT_KEY, 1024, "abc123", SEQUENCER, VERSION_ID, CHECKSUM
        )

        assert recorded.version_id == VERSION_ID
        assert recorded.checksum == CHECKSUM

    def test_sequencer_defaults_to_unknown(self) -> None:
        assert ObjectVersion(OBJECT_KEY, 1024, "abc123").sequencer is None

    def test_version_id_and_checksum_default_to_unknown(self) -> None:
        listed = ObjectVersion(OBJECT_KEY, 1024, "abc123")

        assert listed.version_id is None
        assert listed.checksum is None

    def test_the_literal_null_version_id_is_no_version_id(self) -> None:
        assert version(version_id="null").version_id is None

    @given(VERSION_ID_VALUE)
    def test_keeps_a_real_version_id_verbatim(self, version_id: str) -> None:
        assert version(version_id=version_id).version_id == version_id

    @pytest.mark.parametrize("version_id", BLANKS)
    def test_rejects_a_blank_version_id(self, version_id: str) -> None:
        with pytest.raises(IdentityError):
            version(version_id=version_id)

    @pytest.mark.parametrize("size", [0, 1, 5_000_000_000])
    def test_accepts_zero_and_positive_sizes(self, size: int) -> None:
        assert ObjectVersion(OBJECT_KEY, size, "abc123").size == size

    @given(st.integers(max_value=-1))
    def test_rejects_any_negative_size(self, size: int) -> None:
        with pytest.raises(IdentityError):
            ObjectVersion(OBJECT_KEY, size, "abc123")

    @pytest.mark.parametrize("etag", ["", '"', '""', "  ", '" "', "\t\n"])
    def test_rejects_etags_that_are_blank_once_unquoted(self, etag: str) -> None:
        with pytest.raises(IdentityError):
            version(etag)

    @pytest.mark.parametrize("sequencer", ["", " ", "\t\n"])
    def test_rejects_a_blank_sequencer_when_one_is_given(self, sequencer: str) -> None:
        with pytest.raises(IdentityError):
            version(sequencer=sequencer)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('"abc123"', "abc123"),
            ('"abc123', "abc123"),
            ('abc123"', "abc123"),
            ("abc123", "abc123"),
            ('ab"c123', 'ab"c123'),
            (
                '"d41d8cd98f00b204e9800998ecf8427e-5"',
                "d41d8cd98f00b204e9800998ecf8427e-5",
            ),
        ],
    )
    def test_strips_double_quotes_from_the_ends_of_the_etag_only(
        self, raw: str, expected: str
    ) -> None:
        assert version(raw).etag == expected

    def test_normalises_the_etag_when_a_sequencer_is_given(self) -> None:
        quoted = version('"abc123"', "0055AED6DCD90281E5")

        assert quoted.etag == "abc123"
        assert quoted == version("abc123", "0055AED6DCD90281E5")

    def test_quoted_and_unquoted_etags_are_the_same_version(self) -> None:
        assert version('"abc123"') == version("abc123")

    @given(ETAG)
    def test_quoting_never_changes_the_etag(self, etag: str) -> None:
        assert version(f'"{etag}"').etag == etag
        assert version(f'"{etag}"') == version(etag)

    def test_versions_differ_by_key_and_etag(self) -> None:
        assert version("abc123") != version("def456")
        assert version() != version(key=OTHER_OBJECT_KEY)

    def test_versions_differing_in_etag_stay_different_when_sequencers_match(
        self,
    ) -> None:
        assert version("abc123", SEQUENCER) != version("def456", SEQUENCER)

    def test_versions_differing_only_in_size_are_equal(self) -> None:
        assert version(size=1024) == version(size=2048)

    def test_versions_differing_in_key_stay_different_when_sequencers_match(
        self,
    ) -> None:
        assert version(sequencer=SEQUENCER) != version(
            sequencer=SEQUENCER, key=OTHER_OBJECT_KEY
        )

    def test_versions_differing_only_in_sequencer_are_equal(self) -> None:
        assert version(sequencer=SEQUENCER) == version()
        assert version(sequencer=SEQUENCER) == version(sequencer=LATER_SEQUENCER)

    def test_a_version_keeps_its_sequencer_when_equal_to_one_without(self) -> None:
        sequenced = version(sequencer=SEQUENCER)

        assert sequenced == version()
        assert sequenced.sequencer == SEQUENCER
        assert version().sequencer is None

    def test_a_version_keeps_its_size_when_equal_to_one_of_another_size(self) -> None:
        small = version(size=1)

        assert small == version(size=2)
        assert small.size == 1

    def test_a_version_keeps_its_checksum_when_equal_to_one_without(self) -> None:
        checked = version(version_id=VERSION_ID, checksum=CHECKSUM)

        assert checked == version(version_id=VERSION_ID)
        assert checked.checksum == CHECKSUM

    def test_replacing_the_sequencer_keeps_the_generation_and_the_identity(
        self,
    ) -> None:
        quoted = version('"abc123"')

        resequenced = replace(quoted, sequencer=SEQUENCER)

        assert resequenced.sequencer == SEQUENCER
        assert resequenced.generation == quoted.generation
        assert resequenced == quoted

    def test_dropping_the_sequencer_keeps_the_generation_and_the_identity(
        self,
    ) -> None:
        sequenced = version('"abc123"', SEQUENCER)

        unsequenced = replace(sequenced, sequencer=None)

        assert unsequenced.sequencer is None
        assert unsequenced.generation == sequenced.generation
        assert unsequenced == sequenced

    def test_replacing_the_version_id_changes_the_generation_and_the_identity(
        self,
    ) -> None:
        listed = version()

        versioned = replace(listed, version_id=VERSION_ID)

        assert versioned.generation == f"v:{VERSION_ID}"
        assert versioned != listed

    def test_is_never_equal_to_something_that_is_not_a_version(self) -> None:
        recorded = version()

        assert not equals(recorded, "e:abc123")
        assert not equals(recorded, (OBJECT_KEY, "e:abc123"))
        assert not equals(recorded, OBJECT_KEY)
        assert not equals(recorded, None)


class TestObjectGeneration:
    def test_is_the_version_id_when_s3_supplies_one(self) -> None:
        assert version(version_id=VERSION_ID).generation == f"v:{VERSION_ID}"

    def test_stays_the_version_id_when_a_checksum_is_known_too(self) -> None:
        versioned = version(version_id=VERSION_ID, checksum=CHECKSUM)

        assert versioned.generation == f"v:{VERSION_ID}"

    def test_is_the_sha256_when_only_a_checksum_is_known(self) -> None:
        assert version(checksum=CHECKSUM).generation == f"s:sha256:{SHA256_TEXT}"

    def test_prefers_the_version_id_over_the_sha256_over_the_etag(self) -> None:
        everything_known = version(version_id=VERSION_ID, checksum=CHECKSUM)
        without_version_id = replace(everything_known, version_id=None)
        without_checksum = replace(without_version_id, checksum=None)

        assert everything_known.generation == f"v:{VERSION_ID}"
        assert without_version_id.generation == f"s:sha256:{SHA256_TEXT}"
        assert without_checksum.generation == "e:abc123"

    def test_keeps_the_composite_part_count_of_the_sha256_verbatim(self) -> None:
        composite = version(checksum=COMPOSITE_CHECKSUM)

        assert composite.generation == f"s:sha256:{SHA256_TEXT}-3"

    @pytest.mark.parametrize("part_count", COMPOSITE_PART_COUNTS)
    def test_keeps_any_composite_part_count_verbatim(self, part_count: int) -> None:
        checksum = ObjectChecksum(f"{SHA256_TEXT}-{part_count}", ChecksumType.COMPOSITE)

        assert version(checksum=checksum).generation == (
            f"s:sha256:{SHA256_TEXT}-{part_count}"
        )

    def test_tells_composite_and_full_object_checksums_of_one_digest_apart(
        self,
    ) -> None:
        two_parts = version(
            checksum=ObjectChecksum(f"{SHA256_TEXT}-2", ChecksumType.COMPOSITE)
        )
        three_parts = version(checksum=COMPOSITE_CHECKSUM)
        full_object = version(checksum=CHECKSUM)

        generations = {
            two_parts.generation,
            three_parts.generation,
            full_object.generation,
        }
        assert len(generations) == 3
        assert len({two_parts, three_parts, full_object}) == 3

    def test_keeps_every_character_of_the_base64_sha256_verbatim(self) -> None:
        text = base64.b64encode(bytes([0xFB] * 32)).decode()
        checksum = ObjectChecksum(text, ChecksumType.FULL_OBJECT)

        assert {"+", "/"} <= set(text)
        assert version(checksum=checksum).generation == f"s:sha256:{text}"

    def test_is_the_etag_when_neither_a_version_id_nor_a_checksum_is_known(
        self,
    ) -> None:
        assert version("abc123").generation == "e:abc123"

    def test_strips_the_etag_quotes_from_the_etag_generation(self) -> None:
        assert version('"abc123"').generation == "e:abc123"

    def test_ignores_a_null_version_id_when_a_checksum_is_known(self) -> None:
        assert (
            version(version_id="null", checksum=CHECKSUM).generation
            == f"s:sha256:{SHA256_TEXT}"
        )

    def test_ignores_a_null_version_id_when_no_checksum_is_known(self) -> None:
        assert version(version_id="null").generation == "e:abc123"

    @given(ETAG, st.none() | SEQUENCER_VALUE)
    def test_etag_generation_is_the_normalised_etag_whatever_the_sequencer(
        self, etag: str, sequencer: str | None
    ) -> None:
        assert version(f'"{etag}"', sequencer).generation == f"e:{etag}"

    @given(VERSION_ID_VALUE, st.none() | SEQUENCER_VALUE)
    def test_version_id_generation_is_the_version_id_whatever_the_sequencer(
        self, version_id: str, sequencer: str | None
    ) -> None:
        assert version(sequencer=sequencer, version_id=version_id).generation == (
            f"v:{version_id}"
        )

    @given(st.none() | SEQUENCER_VALUE)
    def test_sha256_generation_is_the_sha256_whatever_the_sequencer(
        self, sequencer: str | None
    ) -> None:
        assert version(sequencer=sequencer, checksum=CHECKSUM).generation == (
            f"s:sha256:{SHA256_TEXT}"
        )

    def test_is_not_the_sequencer_when_one_is_known(self) -> None:
        recorded = version("abc123", SEQUENCER)

        assert recorded.generation == "e:abc123"
        assert SEQUENCER not in recorded.generation

    @given(VERSIONS)
    def test_always_starts_with_exactly_one_typed_prefix(
        self, observed: ObjectVersion
    ) -> None:
        matching = [
            prefix
            for prefix in TYPED_PREFIXES
            if observed.generation.startswith(prefix)
        ]

        assert len(matching) == 1

    @given(VERSIONS)
    def test_does_not_depend_on_the_sequencer(self, observed: ObjectVersion) -> None:
        resequenced = replace(observed, sequencer=None)

        assert resequenced.generation == observed.generation


class TestEtagGeneration:
    @pytest.mark.parametrize(
        ("etag", "expected"),
        [
            ('"abc123"', "e:abc123"),
            ("abc123", "e:abc123"),
            ('"abc123', "e:abc123"),
            ('abc123"', "e:abc123"),
            ('ab"c123', 'e:ab"c123'),
            (
                '"d41d8cd98f00b204e9800998ecf8427e-5"',
                "e:d41d8cd98f00b204e9800998ecf8427e-5",
            ),
        ],
    )
    def test_is_the_etag_with_its_surrounding_quotes_stripped(
        self, etag: str, expected: str
    ) -> None:
        assert identity.etag_generation(etag) == expected

    @pytest.mark.parametrize("etag", ['"abc123"', "abc123", '"abc123', 'ab"c123'])
    def test_equals_the_generation_of_an_unversioned_version_without_a_checksum(
        self, etag: str
    ) -> None:
        assert identity.etag_generation(etag) == version(etag).generation

    @given(ETAG)
    def test_quoting_never_changes_the_generation(self, etag: str) -> None:
        unquoted = identity.etag_generation(etag)

        assert identity.etag_generation(f'"{etag}"') == unquoted
        assert unquoted == version(f'"{etag}"').generation


class TestObjectVersionIdentity:
    def test_versions_of_one_key_and_version_id_are_the_same_whatever_the_size(
        self,
    ) -> None:
        first = version(version_id=VERSION_ID, size=1, sequencer=SEQUENCER)
        second = version(version_id=VERSION_ID, size=2, sequencer=LATER_SEQUENCER)

        assert first == second
        assert hash(first) == hash(second)

    def test_a_checksum_does_not_change_the_identity_of_a_version_id_version(
        self,
    ) -> None:
        plain = version(version_id=VERSION_ID)
        checked = version(version_id=VERSION_ID, checksum=CHECKSUM)

        assert checked == plain
        assert hash(checked) == hash(plain)

    def test_a_version_id_version_differs_from_the_etag_only_version_of_the_object(
        self,
    ) -> None:
        listed = version("abc123")
        versioned = version("abc123", version_id=VERSION_ID)

        assert versioned != listed
        assert listed != versioned

    def test_versions_of_one_key_with_different_version_ids_differ(self) -> None:
        assert version(version_id=VERSION_ID) != version(version_id=OTHER_VERSION_ID)

    def test_sha256_versions_of_one_etag_with_different_checksums_differ(
        self,
    ) -> None:
        assert version(checksum=CHECKSUM) != version(checksum=OTHER_CHECKSUM)

    def test_a_sha256_version_differs_from_the_etag_only_version_of_the_object(
        self,
    ) -> None:
        assert version(checksum=CHECKSUM) != version()

    def test_a_sha256_version_differs_from_a_version_id_version_of_the_object(
        self,
    ) -> None:
        assert version(checksum=CHECKSUM) != version(version_id=VERSION_ID)

    def test_a_composite_checksum_differs_from_its_full_object_digest(self) -> None:
        assert version(checksum=COMPOSITE_CHECKSUM) != version(checksum=CHECKSUM)

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            pytest.param(
                version(version_id=VERSION_ID),
                version(version_id=VERSION_ID, key=OTHER_OBJECT_KEY),
                id="version-id",
            ),
            pytest.param(
                version(checksum=CHECKSUM),
                version(checksum=CHECKSUM, key=OTHER_OBJECT_KEY),
                id="sha256",
            ),
            pytest.param(
                version(),
                version(key=OTHER_OBJECT_KEY),
                id="etag",
            ),
        ],
    )
    def test_the_same_generation_of_another_key_differs(
        self, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        assert first.generation == second.generation
        assert first != second

    def test_versions_with_the_same_key_and_generation_share_a_set_member(
        self,
    ) -> None:
        versions = {
            version(version_id=VERSION_ID, size=1),
            version(version_id=VERSION_ID, size=2, checksum=CHECKSUM),
            version(version_id=VERSION_ID, sequencer=SEQUENCER),
        }

        assert len(versions) == 1

    def test_versions_of_different_generations_are_separate_set_members(self) -> None:
        versions = {
            version(),
            version(version_id=VERSION_ID),
            version(checksum=CHECKSUM),
            version(checksum=OTHER_CHECKSUM),
        }

        assert len(versions) == 4

    def test_works_as_a_dictionary_key_across_size_sequencer_and_checksum(
        self,
    ) -> None:
        receipts = {version(version_id=VERSION_ID): "claimed"}

        later = version(
            version_id=VERSION_ID, size=7, sequencer=SEQUENCER, checksum=CHECKSUM
        )

        assert receipts[later] == "claimed"
        assert version() not in receipts

    @given(VERSIONS, VERSIONS)
    def test_equality_is_exactly_equality_of_key_and_generation(
        self, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        same_identity = (first.key, first.generation) == (second.key, second.generation)

        assert (first == second) == same_identity

    @given(VERSIONS, st.integers(min_value=0, max_value=5), st.none() | SEQUENCER_VALUE)
    def test_versions_differing_only_in_size_and_sequencer_hash_equal(
        self, first: ObjectVersion, size: int, sequencer: str | None
    ) -> None:
        second = replace(first, size=size, sequencer=sequencer)

        assert first == second
        assert hash(first) == hash(second)


class TestObjectVersionLastModified:
    def test_defaults_to_unknown(self) -> None:
        assert version().last_modified is None

    def test_is_the_last_field_so_positional_callers_are_unaffected(self) -> None:
        assert [field.name for field in fields(ObjectVersion)] == [
            "key",
            "size",
            "etag",
            "sequencer",
            "version_id",
            "checksum",
            "last_modified",
        ]

    def test_exposes_the_last_modified_given_as_the_seventh_argument(self) -> None:
        recorded = ObjectVersion(
            OBJECT_KEY, 1024, "abc123", SEQUENCER, VERSION_ID, CHECKSUM, FIRST_AT
        )

        assert recorded.last_modified == FIRST_AT

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    def test_normalises_an_aware_time_in_any_offset_to_utc(
        self, zone: timezone
    ) -> None:
        recorded = modified_version(FIRST_AT.astimezone(zone))

        assert recorded.last_modified == FIRST_AT
        assert recorded.last_modified is not None
        assert recorded.last_modified.tzinfo is UTC

    @given(AWARE_MOMENTS)
    def test_normalises_any_aware_time_to_the_same_instant_in_utc(
        self, moment: datetime
    ) -> None:
        recorded = modified_version(moment)

        assert recorded.last_modified == moment
        assert recorded.last_modified is not None
        assert recorded.last_modified.tzinfo is UTC

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_last_modified(self, naive: datetime) -> None:
        with pytest.raises(IdentityError):
            modified_version(naive)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_replacing_the_last_modified_with_a_naive_time(
        self, naive: datetime
    ) -> None:
        with pytest.raises(IdentityError):
            replace(version(), last_modified=naive)

    @pytest.mark.parametrize("moment", UNNORMALISABLE_TIMESTAMPS)
    def test_rejects_a_time_that_cannot_be_expressed_in_utc(
        self, moment: datetime
    ) -> None:
        with pytest.raises(IdentityError):
            modified_version(moment)

    @pytest.mark.parametrize("moment", EXTREME_UTC_TIMESTAMPS)
    def test_accepts_the_extreme_times_that_utc_can_express(
        self, moment: datetime
    ) -> None:
        assert modified_version(moment).last_modified == moment

    @pytest.mark.parametrize(("version_id", "checksum"), ALL_GENERATIONS)
    def test_versions_differing_only_in_last_modified_are_equal(
        self, version_id: str | None, checksum: ObjectChecksum | None
    ) -> None:
        earlier = modified_version(FIRST_AT, version_id, checksum)
        later = modified_version(LATER_AT, version_id, checksum)
        unknown = modified_version(None, version_id, checksum)

        assert earlier == later
        assert earlier == unknown
        assert hash(earlier) == hash(later) == hash(unknown)
        assert len({earlier, later, unknown}) == 1

    @pytest.mark.parametrize(("version_id", "checksum"), ALL_GENERATIONS)
    def test_replacing_the_last_modified_keeps_the_generation_and_the_identity(
        self, version_id: str | None, checksum: ObjectChecksum | None
    ) -> None:
        earlier = modified_version(FIRST_AT, version_id, checksum)

        later = replace(earlier, last_modified=LATER_AT)

        assert later.last_modified == LATER_AT
        assert later.generation == earlier.generation
        assert later.identity == earlier.identity

    def test_a_version_keeps_its_last_modified_when_equal_to_one_without(self) -> None:
        timed = modified_version(FIRST_AT)

        assert timed == version()
        assert timed.last_modified == FIRST_AT
        assert version().last_modified is None

    def test_works_as_a_dictionary_key_whatever_the_last_modified(self) -> None:
        receipts = {modified_version(FIRST_AT): "claimed"}

        assert receipts[modified_version(LATER_AT)] == "claimed"
        assert receipts[version()] == "claimed"

    def test_versions_differing_in_key_stay_different_when_last_modified_matches(
        self,
    ) -> None:
        timed = modified_version(FIRST_AT)

        other_key = replace(timed, key=OTHER_OBJECT_KEY)

        assert timed != other_key

    @given(VERSIONS, st.none() | AWARE_MOMENTS)
    def test_never_changes_the_generation_the_identity_or_the_hash(
        self, observed: ObjectVersion, moment: datetime | None
    ) -> None:
        retimed = replace(observed, last_modified=moment)

        assert retimed.generation == observed.generation
        assert retimed.identity == observed.identity
        assert retimed == observed
        assert hash(retimed) == hash(observed)

    def test_cannot_be_modified(self) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(modified_version(FIRST_AT), "last_modified", LATER_AT)


class TestObjectVersionGenerationCanRepeat:
    @pytest.mark.parametrize(("version_id", "checksum"), REPEATABLE_GENERATIONS)
    def test_is_true_for_an_etag_or_a_sha256_generation(
        self, version_id: str | None, checksum: ObjectChecksum | None
    ) -> None:
        recorded = modified_version(None, version_id, checksum)

        assert recorded.generation.startswith(("e:", "s:"))
        assert recorded.generation_can_repeat is True

    @pytest.mark.parametrize(("version_id", "checksum"), UNREPEATABLE_GENERATIONS)
    def test_is_false_for_a_version_id_generation(
        self, version_id: str | None, checksum: ObjectChecksum | None
    ) -> None:
        recorded = modified_version(None, version_id, checksum)

        assert recorded.generation.startswith("v:")
        assert recorded.generation_can_repeat is False

    @given(VERSIONS)
    def test_is_false_exactly_when_the_generation_is_a_version_id(
        self, observed: ObjectVersion
    ) -> None:
        assert observed.generation_can_repeat == (
            not observed.generation.startswith("v:")
        )

    @given(VERSIONS, st.none() | AWARE_MOMENTS, st.none() | SEQUENCER_VALUE)
    def test_does_not_depend_on_the_last_modified_or_the_sequencer(
        self, observed: ObjectVersion, moment: datetime | None, sequencer: str | None
    ) -> None:
        retimed = replace(observed, last_modified=moment, sequencer=sequencer)

        assert retimed.generation_can_repeat == observed.generation_can_repeat

    def test_turns_false_once_a_version_id_replaces_an_etag_generation(self) -> None:
        listed = version()

        versioned = replace(listed, version_id=VERSION_ID)

        assert listed.generation_can_repeat is True
        assert versioned.generation_can_repeat is False


class TestPartitionRef:
    def test_exposes_table_keys_and_values(self) -> None:
        reference = partition()

        assert reference.table == INVENTORY
        assert reference.keys == ("year", "month")
        assert reference.values == ("2026", "10")

    def test_as_dict_pairs_keys_with_values_in_key_order(self) -> None:
        pairs = partition().as_dict()

        assert pairs == {"year": "2026", "month": "10"}
        assert list(pairs) == ["year", "month"]

    def test_as_dict_of_a_single_key_has_one_pair(self) -> None:
        assert partition(("year",), ("2026",)).as_dict() == {"year": "2026"}

    def test_as_dict_returns_a_copy_that_does_not_change_the_reference(self) -> None:
        reference = partition()
        pairs = reference.as_dict()

        pairs["year"] = "1999"

        assert reference.as_dict() == {"year": "2026", "month": "10"}

    def test_path_joins_values_with_slashes(self) -> None:
        assert partition().path == "2026/10"

    def test_path_of_a_single_key_has_no_separator(self) -> None:
        assert partition(("year",), ("2026",)).path == "2026"

    @given(st.lists(PARTITION_VALUE, min_size=1, max_size=5))
    def test_path_and_as_dict_preserve_the_values(self, values: list[str]) -> None:
        keys = tuple(f"key{index}" for index in range(len(values)))

        reference = partition(keys, tuple(values))

        assert reference.path.split("/") == values
        assert list(reference.as_dict().values()) == values

    def test_partitions_differ_by_table_keys_and_values(self) -> None:
        assert partition() != PartitionRef(
            TableRef("example_db", "rates"), ("year", "month"), ("2026", "10")
        )
        assert partition() != partition(("month", "year"), ("2026", "10"))
        assert partition() != partition(values=("2026", "11"))

    def test_rejects_empty_keys(self) -> None:
        with pytest.raises(IdentityError):
            partition((), ())

    @pytest.mark.parametrize(
        ("keys", "values"),
        [
            (("year", "month"), ("2026",)),
            (("year",), ("2026", "10")),
        ],
    )
    def test_rejects_keys_and_values_of_different_length(
        self, keys: tuple[str, ...], values: tuple[str, ...]
    ) -> None:
        with pytest.raises(IdentityError):
            partition(keys, values)

    @pytest.mark.parametrize(
        ("keys", "values"),
        [
            (("", "month"), ("2026", "10")),
            (("year", " "), ("2026", "10")),
            (("\t",), ("2026",)),
        ],
    )
    def test_rejects_blank_keys(
        self, keys: tuple[str, ...], values: tuple[str, ...]
    ) -> None:
        with pytest.raises(IdentityError):
            partition(keys, values)

    @pytest.mark.parametrize(
        ("keys", "values"),
        [
            (("year", "year"), ("2026", "2027")),
            (("year", "year"), ("2026", "2026")),
            (("year", "month", "year"), ("2026", "10", "2027")),
        ],
    )
    def test_rejects_duplicate_keys(
        self, keys: tuple[str, ...], values: tuple[str, ...]
    ) -> None:
        with pytest.raises(IdentityError):
            partition(keys, values)

    @pytest.mark.parametrize(
        ("keys", "values"),
        [
            (("year", "month"), ("2026", "")),
            (("year", "month"), ("", "10")),
            (("year",), ("",)),
        ],
    )
    def test_rejects_empty_values(
        self, keys: tuple[str, ...], values: tuple[str, ...]
    ) -> None:
        with pytest.raises(IdentityError):
            partition(keys, values)

    @pytest.mark.parametrize(
        ("keys", "values"),
        [
            (("year", "month"), ("2026/10", "11")),
            (("year", "month"), ("2026", "/")),
            (("year",), ("/2026",)),
            (("year",), ("2026/",)),
        ],
    )
    def test_rejects_values_containing_a_slash(
        self, keys: tuple[str, ...], values: tuple[str, ...]
    ) -> None:
        with pytest.raises(IdentityError):
            partition(keys, values)


class TestWriteEvidence:
    def test_exposes_the_sequencer_and_the_last_modified_in_that_order(self) -> None:
        sequencer = identity.Sequencer(SEQUENCER)

        evidence = identity.WriteEvidence(sequencer, FIRST_AT)

        assert evidence.sequencer == sequencer
        assert evidence.last_modified == FIRST_AT

    def test_a_sequencer_alone_is_evidence(self) -> None:
        evidence = identity.WriteEvidence(sequencer=identity.Sequencer(SEQUENCER))

        assert evidence.sequencer == identity.Sequencer(SEQUENCER)
        assert evidence.last_modified is None

    def test_a_last_modified_alone_is_evidence(self) -> None:
        evidence = identity.WriteEvidence(last_modified=FIRST_AT)

        assert evidence.sequencer is None
        assert evidence.last_modified == FIRST_AT

    def test_rejects_evidence_without_any_field(self) -> None:
        with pytest.raises(IdentityError):
            identity.WriteEvidence()

    def test_rejects_evidence_whose_fields_are_all_none(self) -> None:
        with pytest.raises(IdentityError):
            identity.WriteEvidence(None, None)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_last_modified(self, naive: datetime) -> None:
        with pytest.raises(IdentityError):
            identity.WriteEvidence(last_modified=naive)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_last_modified_next_to_a_sequencer(
        self, naive: datetime
    ) -> None:
        with pytest.raises(IdentityError):
            identity.WriteEvidence(identity.Sequencer(SEQUENCER), naive)

    @pytest.mark.parametrize("moment", UNNORMALISABLE_TIMESTAMPS)
    def test_rejects_a_last_modified_that_cannot_be_expressed_in_utc(
        self, moment: datetime
    ) -> None:
        with pytest.raises(IdentityError):
            identity.WriteEvidence(last_modified=moment)

    @pytest.mark.parametrize("moment", EXTREME_UTC_TIMESTAMPS)
    def test_accepts_the_extreme_last_modified_times_that_utc_can_express(
        self, moment: datetime
    ) -> None:
        assert identity.WriteEvidence(last_modified=moment).last_modified == moment

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    def test_normalises_an_aware_last_modified_in_any_offset_to_utc(
        self, zone: timezone
    ) -> None:
        evidence = identity.WriteEvidence(last_modified=FIRST_AT.astimezone(zone))

        assert evidence.last_modified == FIRST_AT
        assert evidence.last_modified is not None
        assert evidence.last_modified.tzinfo is UTC

    @given(AWARE_MOMENTS)
    def test_normalises_any_aware_last_modified_to_the_same_instant_in_utc(
        self, moment: datetime
    ) -> None:
        evidence = identity.WriteEvidence(identity.Sequencer(SEQUENCER), moment)

        assert evidence.last_modified == moment
        assert evidence.last_modified is not None
        assert evidence.last_modified.tzinfo is UTC

    def test_equal_evidence_is_equal_and_hashes_equal(self) -> None:
        first = identity.WriteEvidence(
            identity.Sequencer("55aed6"), FIRST_AT.astimezone(NEW_YORK_WINTER)
        )
        second = identity.WriteEvidence(identity.Sequencer("0055AED6"), FIRST_AT)

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    def test_evidence_of_a_different_sequencer_or_time_differs(self) -> None:
        recorded = identity.WriteEvidence(identity.Sequencer(SEQUENCER), FIRST_AT)

        assert recorded != identity.WriteEvidence(
            identity.Sequencer(LATER_SEQUENCER), FIRST_AT
        )
        assert recorded != identity.WriteEvidence(
            identity.Sequencer(SEQUENCER), LATER_AT
        )
        assert recorded != identity.WriteEvidence(identity.Sequencer(SEQUENCER))
        assert recorded != identity.WriteEvidence(last_modified=FIRST_AT)

    @pytest.mark.parametrize("field_name", ["sequencer", "last_modified"])
    def test_cannot_be_modified(self, field_name: str) -> None:
        evidence = identity.WriteEvidence(identity.Sequencer(SEQUENCER), FIRST_AT)

        with pytest.raises(FrozenInstanceError):
            assign(evidence, field_name, None)

    def test_carries_no_instance_dictionary(self) -> None:
        evidence = identity.WriteEvidence(last_modified=FIRST_AT)

        assert not hasattr(evidence, "__dict__")


class TestWriteEvidenceDescribesANewerWriteThan:
    @pytest.mark.parametrize(("older", "newer"), OLDER_AND_NEWER_WRITES)
    def test_the_evidence_of_a_later_write_describes_a_newer_write(
        self, older: WriteEvidence, newer: WriteEvidence
    ) -> None:
        assert newer.describes_a_newer_write_than(older)

    @pytest.mark.parametrize(("older", "newer"), OLDER_AND_NEWER_WRITES)
    def test_the_evidence_of_an_earlier_write_does_not(
        self, older: WriteEvidence, newer: WriteEvidence
    ) -> None:
        assert not older.describes_a_newer_write_than(newer)

    @pytest.mark.parametrize(("held", "seen", "_merged"), THE_SAME_WRITE_SEEN_TWICE)
    def test_the_evidence_of_the_same_write_does_not_in_either_direction(
        self, held: WriteEvidence, seen: WriteEvidence, _merged: WriteEvidence
    ) -> None:
        assert not seen.describes_a_newer_write_than(held)
        assert not held.describes_a_newer_write_than(seen)

    @pytest.mark.parametrize("moment", INCOMPARABLE_MOMENTS)
    def test_a_sequencer_alone_and_a_time_alone_never_describe_a_newer_write(
        self, moment: datetime
    ) -> None:
        sequenced_alone = sequenced(SEQUENCER_B)
        timed_alone = timed(moment)

        assert not sequenced_alone.describes_a_newer_write_than(timed_alone)
        assert not timed_alone.describes_a_newer_write_than(sequenced_alone)

    def test_equal_sequencers_never_fall_through_to_the_last_modified_times(
        self,
    ) -> None:
        held = sequenced_at(SEQUENCER_B, MOMENT_A)
        seen = sequenced_at(SEQUENCER_B, MOMENT_C)

        assert not seen.describes_a_newer_write_than(held)

    def test_two_sequencers_decide_whatever_the_last_modified_times_say(self) -> None:
        held = sequenced_at(SEQUENCER_C, MOMENT_A)
        seen = sequenced_at(SEQUENCER_B, MOMENT_C)

        assert not seen.describes_a_newer_write_than(held)
        assert held.describes_a_newer_write_than(seen)

    def test_a_later_instant_in_another_zone_describes_a_newer_write(self) -> None:
        held = timed(FIRST_AT.astimezone(NEW_YORK_WINTER))
        seen = timed(LATER_AT.astimezone(UTC_PLUS_FIVE))

        assert seen.describes_a_newer_write_than(held)
        assert not held.describes_a_newer_write_than(seen)

    @given(held=ANY_EVIDENCE, seen=ANY_EVIDENCE)
    def test_never_holds_both_ways(
        self, held: WriteEvidence, seen: WriteEvidence
    ) -> None:
        assert not (
            held.describes_a_newer_write_than(seen)
            and seen.describes_a_newer_write_than(held)
        )

    @given(evidence=ANY_EVIDENCE)
    def test_evidence_is_never_newer_than_itself(self, evidence: WriteEvidence) -> None:
        assert not evidence.describes_a_newer_write_than(evidence)


class TestWriteEvidenceDescribesTheSameWriteAs:
    @pytest.mark.parametrize(("held", "seen", "_merged"), THE_SAME_WRITE_SEEN_TWICE)
    def test_holds_in_both_directions_for_the_evidence_of_one_write(
        self, held: WriteEvidence, seen: WriteEvidence, _merged: WriteEvidence
    ) -> None:
        assert seen.describes_the_same_write_as(held)
        assert held.describes_the_same_write_as(seen)

    @pytest.mark.parametrize(("older", "newer"), OLDER_AND_NEWER_WRITES)
    def test_does_not_hold_for_the_evidence_of_different_writes(
        self, older: WriteEvidence, newer: WriteEvidence
    ) -> None:
        assert not older.describes_the_same_write_as(newer)
        assert not newer.describes_the_same_write_as(older)

    @pytest.mark.parametrize("moment", INCOMPARABLE_MOMENTS)
    def test_does_not_hold_for_a_sequencer_alone_and_a_time_alone(
        self, moment: datetime
    ) -> None:
        sequenced_alone = sequenced(SEQUENCER_B)
        timed_alone = timed(moment)

        assert not sequenced_alone.describes_the_same_write_as(timed_alone)
        assert not timed_alone.describes_the_same_write_as(sequenced_alone)

    def test_equal_sequencers_describe_one_write_whatever_the_last_modified_times(
        self,
    ) -> None:
        first = sequenced_at(SEQUENCER_B, MOMENT_A)
        second = sequenced_at(SEQUENCER_B, MOMENT_C)

        assert first.describes_the_same_write_as(second)

    def test_different_sequencers_never_describe_one_write_even_at_the_same_instant(
        self,
    ) -> None:
        first = sequenced_at(SEQUENCER_A, MOMENT_B)
        second = sequenced_at(SEQUENCER_B, MOMENT_B)

        assert not first.describes_the_same_write_as(second)

    def test_sequencers_written_with_other_padding_and_case_describe_one_write(
        self,
    ) -> None:
        first = sequenced(Sequencer("0055aed6dcd90281e5"))
        second = sequenced(Sequencer("55AED6DCD90281E5"))

        assert first.describes_the_same_write_as(second)

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    def test_the_same_instant_in_any_zone_describes_one_write(
        self, zone: timezone
    ) -> None:
        first = timed(FIRST_AT)
        second = timed(FIRST_AT.astimezone(zone))

        assert first.describes_the_same_write_as(second)

    @given(evidence=ANY_EVIDENCE)
    def test_evidence_describes_the_same_write_as_itself(
        self, evidence: WriteEvidence
    ) -> None:
        assert evidence.describes_the_same_write_as(evidence)

    @given(first=ANY_EVIDENCE, second=ANY_EVIDENCE)
    def test_is_symmetric(self, first: WriteEvidence, second: WriteEvidence) -> None:
        assert first.describes_the_same_write_as(
            second
        ) is second.describes_the_same_write_as(first)

    @given(first=ANY_EVIDENCE, second=ANY_EVIDENCE)
    def test_never_holds_when_either_evidence_describes_a_newer_write(
        self, first: WriteEvidence, second: WriteEvidence
    ) -> None:
        is_ordered = first.describes_a_newer_write_than(
            second
        ) or second.describes_a_newer_write_than(first)

        assert not (is_ordered and first.describes_the_same_write_as(second))


class TestWriteEvidenceMergedWith:
    @pytest.mark.parametrize(
        ("older", "newer"), OLDER_AND_NEWER_WRITES_REPLACING_THE_HELD_EVIDENCE
    )
    def test_evidence_of_a_newer_write_replaces_the_held_evidence_exactly(
        self, older: WriteEvidence, newer: WriteEvidence
    ) -> None:
        assert older.merged_with(newer) == newer

    @pytest.mark.parametrize(("older", "newer"), OLDER_AND_NEWER_WRITES)
    def test_evidence_of_an_older_write_leaves_the_held_evidence_unchanged(
        self, older: WriteEvidence, newer: WriteEvidence
    ) -> None:
        assert newer.merged_with(older) == newer

    @pytest.mark.parametrize(("held", "seen", "merged"), THE_SAME_WRITE_SEEN_TWICE)
    def test_evidence_of_the_same_write_fills_each_missing_field_except_a_sequencer_the_held_time_alone_lacks(
        self, held: WriteEvidence, seen: WriteEvidence, merged: WriteEvidence
    ) -> None:
        assert held.merged_with(seen) == merged

    @pytest.mark.parametrize(
        ("held", "seen", "merged"), TIME_ALONE_MARKS_MEETING_A_SEQUENCED_WRITE
    )
    def test_a_time_alone_never_gains_a_sequencer_from_the_evidence_it_meets(
        self, held: WriteEvidence, seen: WriteEvidence, merged: WriteEvidence
    ) -> None:
        assert held.merged_with(seen) == merged

    def test_a_time_alone_and_the_same_write_with_a_sequencer_keep_whichever_is_held(
        self,
    ) -> None:
        time_alone = timed(MOMENT_B)
        with_a_sequencer = sequenced_at(SEQUENCER_B, MOMENT_B)

        assert time_alone.merged_with(with_a_sequencer) == time_alone
        assert with_a_sequencer.merged_with(time_alone) == with_a_sequencer

    @pytest.mark.parametrize("moment", INCOMPARABLE_MOMENTS)
    def test_a_time_alone_leaves_a_sequencer_alone_unchanged(
        self, moment: datetime
    ) -> None:
        held = sequenced(SEQUENCER_B)

        assert held.merged_with(timed(moment)) == held

    @pytest.mark.parametrize("moment", INCOMPARABLE_MOMENTS)
    def test_a_sequencer_alone_leaves_a_time_alone_unchanged(
        self, moment: datetime
    ) -> None:
        held = timed(moment)

        assert held.merged_with(sequenced(SEQUENCER_B)) == held

    def test_a_newer_write_drops_the_fields_it_lacks_instead_of_keeping_the_held_ones(
        self,
    ) -> None:
        held = sequenced_at(SEQUENCER_B, MOMENT_B)

        merged = held.merged_with(timed(MOMENT_C))

        assert merged.sequencer is None
        assert merged.last_modified == MOMENT_C

    def test_a_newer_sequencer_alone_drops_the_held_time(self) -> None:
        held = sequenced_at(SEQUENCER_B, MOMENT_C)

        merged = held.merged_with(sequenced(SEQUENCER_C))

        assert merged.sequencer == SEQUENCER_C
        assert merged.last_modified is None

    def test_a_same_write_in_other_padding_and_zones_is_merged_into_canonical_values(
        self,
    ) -> None:
        held = sequenced(Sequencer("0055aed6dcd90281e5"))
        seen = sequenced_at(
            Sequencer("55AED6DCD90281E5"), FIRST_AT.astimezone(NEW_YORK_WINTER)
        )

        merged = held.merged_with(seen)

        assert merged == sequenced_at(SEQUENCER_B, FIRST_AT)
        assert merged.last_modified is not None
        assert merged.last_modified.tzinfo is UTC

    @given(held=ANY_EVIDENCE, seen=ANY_EVIDENCE)
    def test_never_regresses_to_an_older_write_than_the_held_evidence(
        self, held: WriteEvidence, seen: WriteEvidence
    ) -> None:
        assert not held.describes_a_newer_write_than(held.merged_with(seen))

    @given(held=ANY_EVIDENCE, seen=ANY_EVIDENCE)
    def test_leaves_the_seen_evidence_no_newer_than_the_result(
        self, held: WriteEvidence, seen: WriteEvidence
    ) -> None:
        assert not seen.describes_a_newer_write_than(held.merged_with(seen))

    @given(held=ANY_EVIDENCE, seen=ANY_EVIDENCE)
    def test_merging_the_same_evidence_again_changes_nothing(
        self, held: WriteEvidence, seen: WriteEvidence
    ) -> None:
        merged = held.merged_with(seen)

        assert merged.merged_with(seen) == merged

    @given(held=EVIDENCE_WITH_A_SEQUENCER, seen=ANY_EVIDENCE)
    def test_evidence_holding_a_sequencer_merges_into_one_of_the_two_unless_they_describe_the_same_write(
        self, held: WriteEvidence, seen: WriteEvidence
    ) -> None:
        merged = held.merged_with(seen)

        assert merged in (held, seen) or held.describes_the_same_write_as(seen)

    @given(held=EVIDENCE_WITHOUT_A_SEQUENCER, seen=ANY_EVIDENCE)
    def test_evidence_without_a_sequencer_never_gains_one(
        self, held: WriteEvidence, seen: WriteEvidence
    ) -> None:
        merged = held.merged_with(seen)

        assert merged.sequencer is None
        assert merged.last_modified in (held.last_modified, seen.last_modified)

    @given(evidence=ANY_EVIDENCE)
    def test_evidence_merged_with_itself_is_unchanged(
        self, evidence: WriteEvidence
    ) -> None:
        assert evidence.merged_with(evidence) == evidence

    @given(pair=PAIRS_BOTH_OR_NEITHER_HOLDING_A_SEQUENCER)
    def test_evidence_merges_the_same_in_either_order_when_both_or_neither_hold_a_sequencer(
        self, pair: tuple[WriteEvidence, WriteEvidence]
    ) -> None:
        first, second = pair

        assert first.merged_with(second) == second.merged_with(first)

    @pytest.mark.parametrize(
        "deliveries", ORDERS_OF_ONE_WRITE_STARTING_WITH_A_SEQUENCER
    )
    def test_the_deliveries_of_one_write_merge_into_its_whole_evidence_in_any_order_that_does_not_start_with_the_time_alone(
        self, deliveries: list[WriteEvidence]
    ) -> None:
        merged = reduce(WriteEvidence.merged_with, deliveries)

        assert merged == sequenced_at(SEQUENCER_B, MOMENT_B)

    @pytest.mark.parametrize(
        "deliveries", ORDERS_OF_ONE_WRITE_STARTING_WITH_THE_RECONCILE
    )
    def test_the_deliveries_of_one_write_merge_into_the_time_alone_when_it_comes_first(
        self, deliveries: list[WriteEvidence]
    ) -> None:
        merged = reduce(WriteEvidence.merged_with, deliveries)

        assert merged == timed(MOMENT_B)


class TestValueSemantics:
    @pytest.mark.parametrize(("first", "second"), EQUAL_PAIRS)
    def test_equal_values_hash_equal(self, first: Hashable, second: Hashable) -> None:
        assert first == second
        assert hash(first) == hash(second)

    @pytest.mark.parametrize(("first", "second"), EQUAL_PAIRS)
    def test_equal_values_share_one_set_member_and_one_dict_slot(
        self, first: Hashable, second: Hashable
    ) -> None:
        assert len({first, second}) == 1
        assert {first: "recorded"}[second] == "recorded"

    @pytest.mark.parametrize(("instance", "field_name"), IMMUTABLE_FIELDS)
    def test_cannot_be_modified(self, instance: object, field_name: str) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(instance, field_name, "changed")

    @pytest.mark.parametrize(
        "instance",
        [INVENTORY, OBJECT_KEY, version(), CHECKSUM, partition()],
        ids=[
            "table-ref",
            "object-key",
            "object-version",
            "object-checksum",
            "partition-ref",
        ],
    )
    def test_carries_no_instance_dictionary(self, instance: object) -> None:
        assert not hasattr(instance, "__dict__")
