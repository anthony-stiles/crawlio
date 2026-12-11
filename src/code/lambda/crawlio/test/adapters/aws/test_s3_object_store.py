import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from io import BytesIO
from itertools import islice
from threading import Event, Thread
from typing import Self

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from crawlio.adapters.aws.s3_object_store import S3ByteSource, S3ObjectStore
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
)
from crawlio.domain.layout import S3Location
from crawlio.ports.byte_source import (
    InvalidByteRange,
    ObjectGenerationChanged,
    ObjectRemoved,
)
from crawlio.ports.object_store import ObjectStore
from hypothesis import given, settings
from hypothesis import strategies as st
from moto import mock_aws
from moto.core.utils import utcnow as moto_utcnow
from moto.s3 import models as moto_s3_models
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import CompletedPartTypeDef

from ...contracts.object_store_contract import (
    BUCKET,
    CONTENT,
    DIRECT_KEY,
    INVENTORY,
    OBJECT_REMOVED_HELD_XFAIL,
    OCTOBER_2026_KEY,
    OCTOBER_2026_OTHER_KEY,
    OTHER_BUCKET,
    OTHER_BUCKET_KEY,
    SEQUENCER,
    YEAR_2025,
    YEAR_2026,
    ZURICH,
    ZURICH_KEY,
    RemovalHeldObjectStoreContract,
    full_object_checksum_of,
    inventory_key,
)

PINNED_ETAG = "9e107d9d372bb6826bd81d3542a419d6"
OTHER_ETAG = "0123456789abcdef0123456789abcdef"
PINNED_VERSION = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), PINNED_ETAG)
VERSION_ID = "3sL4kqtJlcpXroDTDmJ.rmSpXd3dIFRO"
VERSION_ID_PINNED_VERSION = ObjectVersion(
    OCTOBER_2026_KEY, len(CONTENT), PINNED_ETAG, version_id=VERSION_ID
)
ETAG_PIN = {"IfMatch": f'"{PINNED_ETAG}"'}
VERSION_ID_PIN = {"VersionId": VERSION_ID}
CHECKSUM_MODE = {"ChecksumMode": "ENABLED"}
FULL_OBJECT_SHA256 = full_object_checksum_of(CONTENT).sha256
COMPOSITE_SHA256 = f"{FULL_OBJECT_SHA256}-3"
OTHER_BUCKET_INVENTORY = S3Location(OTHER_BUCKET, INVENTORY.prefix)
FIRST_TOKEN = "token-1"
SECOND_TOKEN = "token-2"
FIVE_MEBIBYTES = 5 * 1024 * 1024
FIRST_PART = bytes(range(256)) * (FIVE_MEBIBYTES // 256)
SECOND_PART = b"tail"
PRINTABLE_CHARACTERS = st.one_of(
    st.characters(categories=("L", "N", "P", "S")),
    st.sampled_from(" +%"),
)
RELATIVE_KEYS = st.text(PRINTABLE_CHARACTERS, min_size=1, max_size=40).filter(
    lambda text: not text.startswith("/")
)


@st.composite
def content_with_valid_range(draw: st.DrawFn) -> tuple[bytes, int, int]:
    content = draw(st.binary(min_size=1, max_size=128))
    offset = draw(st.integers(min_value=0, max_value=len(content) - 1))
    length = draw(st.integers(min_value=1, max_value=len(content) - offset))

    return content, offset, length


@dataclass(frozen=True, slots=True)
class StubbedS3:
    client: S3Client
    stubber: Stubber


class MotoClock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._elapsed = timedelta(0)
        monkeypatch.setattr(
            moto_s3_models, "utcnow", lambda: moto_utcnow() + self._elapsed
        )

    def advance_one_second(self) -> None:
        self._elapsed += timedelta(seconds=1)


@contextmanager
def moto_s3_client(session: boto3.Session) -> Iterator[S3Client]:
    with mock_aws():
        client = session.client("s3")
        client.create_bucket(Bucket=BUCKET)
        client.create_bucket(Bucket=OTHER_BUCKET)
        yield client


@pytest.fixture
def s3_client(aws_session: boto3.Session) -> Iterator[S3Client]:
    with moto_s3_client(aws_session) as client:
        yield client


@pytest.fixture
def stubbed_s3(aws_session: boto3.Session) -> Iterator[StubbedS3]:
    client = aws_session.client("s3")
    with Stubber(client) as stubber:
        yield StubbedS3(client, stubber)
        stubber.assert_no_pending_responses()


def object_body(data: bytes) -> StreamingBody:
    return StreamingBody(BytesIO(data), len(data))


def get_object_params(key: ObjectKey, range_header: str, etag: str) -> dict[str, str]:
    return {
        "Bucket": key.bucket,
        "Key": key.key,
        "Range": range_header,
        "IfMatch": f'"{etag}"',
    }


def upload_in_two_parts(
    client: S3Client, key: ObjectKey, first_part: bytes, second_part: bytes
) -> None:
    upload_id = client.create_multipart_upload(Bucket=key.bucket, Key=key.key)[
        "UploadId"
    ]
    parts: list[CompletedPartTypeDef] = []
    for number, body in enumerate((first_part, second_part), start=1):
        uploaded = client.upload_part(
            Bucket=key.bucket,
            Key=key.key,
            UploadId=upload_id,
            PartNumber=number,
            Body=body,
        )
        parts.append({"ETag": uploaded["ETag"], "PartNumber": number})
    client.complete_multipart_upload(
        Bucket=key.bucket,
        Key=key.key,
        UploadId=upload_id,
        MultipartUpload={"Parts": parts},
    )


def object_summary(key: ObjectKey, size: int, etag: str) -> dict[str, str | int]:
    return {"Key": key.key, "Size": size, "ETag": f'"{etag}"'}


def dated_object_summary(
    key: ObjectKey, size: int, etag: str, last_modified: datetime
) -> dict[str, str | int | datetime]:
    return {**object_summary(key, size, etag), "LastModified": last_modified}


def list_objects_params(location: S3Location) -> dict[str, str]:
    return {"Bucket": location.bucket, "Prefix": location.prefix}


def list_prefixes_params(location: S3Location) -> dict[str, str]:
    return {**list_objects_params(location), "Delimiter": "/"}


def prefix_summary(location: S3Location) -> dict[str, str]:
    return {"Prefix": location.prefix}


def object_params(pin: dict[str, str]) -> dict[str, str]:
    return {"Bucket": OCTOBER_2026_KEY.bucket, "Key": OCTOBER_2026_KEY.key, **pin}


def ranged_object_params(pin: dict[str, str], range_header: str) -> dict[str, str]:
    return {**object_params(pin), "Range": range_header}


def head_response(**fields: str | int | datetime) -> dict[str, str | int | datetime]:
    return {"ContentLength": len(CONTENT), "ETag": f'"{PINNED_ETAG}"', **fields}


def add_client_error(
    stubbed_s3: StubbedS3,
    operation: str,
    error_code: str,
    http_status: int,
    expected_params: dict[str, str],
) -> None:
    stubbed_s3.stubber.add_client_error(
        operation,
        service_error_code=error_code,
        http_status_code=http_status,
        expected_params=expected_params,
    )


def add_ranged_read(
    stubbed_s3: StubbedS3,
    pin: dict[str, str],
    range_header: str,
    body: bytes,
    last_modified: datetime,
) -> None:
    stubbed_s3.stubber.add_response(
        "get_object",
        {"Body": object_body(body), "LastModified": last_modified},
        ranged_object_params(pin, range_header),
    )


def assert_whole_second_utc(actual: datetime | None, expected: datetime) -> None:
    assert actual is not None
    assert actual == expected
    assert actual.tzinfo == UTC
    assert actual.microsecond == 0


class BodyReadInterrupted(Exception):
    pass


class InterruptedBody:
    def read(self, _amount: int | None = None) -> bytes:
        raise BodyReadInterrupted


def add_ranged_read_without_last_modified(
    stubbed_s3: StubbedS3, pin: dict[str, str], range_header: str, body: bytes
) -> None:
    stubbed_s3.stubber.add_response(
        "get_object",
        {"Body": object_body(body)},
        ranged_object_params(pin, range_header),
    )


def add_interrupted_read(
    stubbed_s3: StubbedS3,
    pin: dict[str, str],
    range_header: str,
    last_modified: datetime,
) -> None:
    stubbed_s3.stubber.add_response(
        "get_object",
        {"Body": InterruptedBody(), "LastModified": last_modified},
        ranged_object_params(pin, range_header),
    )


@dataclass(frozen=True, slots=True)
class ConversionGate:
    entered: Event
    released: Event


def last_modified_held_during_conversion(
    gate: ConversionGate, value: datetime
) -> datetime:
    class HeldLastModified(datetime):
        def astimezone(self, tz: tzinfo | None = None) -> Self:
            gate.entered.set()
            gate.released.wait(GATE_TIMEOUT_SECONDS)

            return super().astimezone(tz)

    return HeldLastModified.fromisoformat(value.isoformat())


def enable_versioning(client: S3Client, bucket: str) -> None:
    client.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )


def assert_reported_for(
    reported: ObjectRemoved | ObjectGenerationChanged,
    version: ObjectVersion,
    error_code: str,
) -> None:
    cause = reported.__cause__

    assert reported.key == version.key.key
    assert reported.expected_generation == version.generation
    assert isinstance(cause, ClientError)
    assert cause.response["Error"]["Code"] == error_code


GONE_OR_CHANGED_ERRORS = [
    pytest.param("NoSuchKey", 404, id="no-such-key"),
    pytest.param("404", 404, id="bare-404"),
    pytest.param("PreconditionFailed", 412, id="precondition-failed"),
    pytest.param("412", 412, id="bare-412"),
]
UNAVAILABLE_VERSION_ID_ERRORS = [
    *GONE_OR_CHANGED_ERRORS,
    pytest.param("NoSuchVersion", 404, id="no-such-version"),
    pytest.param("InvalidArgument", 400, id="invalid-version-id"),
]
HEAD_VERSION_ID_ERRORS = [
    *UNAVAILABLE_VERSION_ID_ERRORS,
    pytest.param("400", 400, id="bare-400-of-a-bodyless-head"),
]
PINNED_VERSIONS = [
    pytest.param(PINNED_VERSION, id="etag-pinned"),
    pytest.param(VERSION_ID_PINNED_VERSION, id="version-id-pinned"),
]
LAST_MODIFIED = datetime(2026, 10, 5, 12, 30, 15, tzinfo=UTC)
NEWER_LAST_MODIFIED = datetime(2026, 10, 6, 8, 45, 0, tzinfo=UTC)
EARLIER_LAST_MODIFIED = datetime(2001, 9, 9, 1, 46, 40, tzinfo=UTC)
GATE_TIMEOUT_SECONDS = 5
SECOND_READER_GRACE_SECONDS = 0.1
UTC_OFFSETS = [
    pytest.param(timedelta(hours=2), id="east-of-utc"),
    pytest.param(timedelta(hours=-5), id="west-of-utc"),
    pytest.param(timedelta(hours=5, minutes=45), id="fractional-hour-offset"),
]
FAILED_READS = [
    pytest.param("PreconditionFailed", 412, ObjectGenerationChanged, id="generation"),
    pytest.param("SlowDown", 503, ClientError, id="propagated"),
]
GET_REMOVAL_ERROR_CODES = ["NoSuchKey", "NoSuchVersion"]
HEAD_REMOVAL_ERROR_CODES = ["404", "NoSuchVersion"]
PINNED_VERSIONS_WITH_PINS = [
    pytest.param(PINNED_VERSION, ETAG_PIN, id="etag-pinned"),
    pytest.param(VERSION_ID_PINNED_VERSION, VERSION_ID_PIN, id="version-id-pinned"),
]
HEAD_REQUESTS = [
    pytest.param(PINNED_VERSION, False, object_params(ETAG_PIN), id="etag"),
    pytest.param(
        PINNED_VERSION,
        True,
        {**object_params(ETAG_PIN), **CHECKSUM_MODE},
        id="etag-with-checksum",
    ),
    pytest.param(
        VERSION_ID_PINNED_VERSION,
        False,
        object_params(VERSION_ID_PIN),
        id="version-id",
    ),
    pytest.param(
        VERSION_ID_PINNED_VERSION,
        True,
        {**object_params(VERSION_ID_PIN), **CHECKSUM_MODE},
        id="version-id-with-checksum",
    ),
]
CHECKSUM_RESPONSES = [
    pytest.param(
        {"ChecksumSHA256": FULL_OBJECT_SHA256, "ChecksumType": "FULL_OBJECT"},
        ObjectChecksum(FULL_OBJECT_SHA256, ChecksumType.FULL_OBJECT),
        id="full-object",
    ),
    pytest.param(
        {"ChecksumSHA256": COMPOSITE_SHA256, "ChecksumType": "COMPOSITE"},
        ObjectChecksum(COMPOSITE_SHA256, ChecksumType.COMPOSITE),
        id="composite",
    ),
    pytest.param(
        {"ChecksumSHA256": FULL_OBJECT_SHA256},
        ObjectChecksum(FULL_OBJECT_SHA256, ChecksumType.FULL_OBJECT),
        id="without-type",
    ),
    pytest.param(
        {"ChecksumSHA256": COMPOSITE_SHA256},
        ObjectChecksum(COMPOSITE_SHA256, ChecksumType.COMPOSITE),
        id="without-type-with-part-suffix",
    ),
]


MALFORMED_CHECKSUM_RESPONSES = [
    pytest.param(
        {"ChecksumSHA256": COMPOSITE_SHA256, "ChecksumType": "FULL_OBJECT"},
        id="part-count-on-a-full-object-checksum",
    ),
    pytest.param(
        {"ChecksumSHA256": FULL_OBJECT_SHA256, "ChecksumType": "COMPOSITE"},
        id="composite-without-a-part-count",
    ),
    pytest.param(
        {"ChecksumSHA256": "AAAA", "ChecksumType": "FULL_OBJECT"},
        id="digest-of-the-wrong-size",
    ),
]


class TestS3ObjectStore(RemovalHeldObjectStoreContract):
    client: S3Client
    moto_clock: MotoClock

    @pytest.fixture(autouse=True)
    def attach_client(self, s3_client: S3Client) -> None:
        self.client = s3_client

    @pytest.fixture(autouse=True)
    def attach_moto_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.moto_clock = MotoClock(monkeypatch)

    def let_a_second_pass(self) -> None:
        self.moto_clock.advance_one_second()

    @pytest.fixture
    def object_store(self, s3_client: S3Client) -> ObjectStore:
        return S3ObjectStore(s3_client)

    @pytest.fixture
    def versioned_object_store(self, s3_client: S3Client) -> ObjectStore:
        enable_versioning(s3_client, BUCKET)
        enable_versioning(s3_client, OTHER_BUCKET)

        return S3ObjectStore(s3_client)

    def put_object(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        self.client.put_object(Bucket=key.bucket, Key=key.key, Body=data)

    def put_object_with_sha256(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        self.client.put_object(
            Bucket=key.bucket, Key=key.key, Body=data, ChecksumAlgorithm="SHA256"
        )

    def delete_object(self, object_store: ObjectStore, key: ObjectKey) -> None:
        self.client.delete_object(Bucket=key.bucket, Key=key.key)

    def delete_object_version(
        self, object_store: ObjectStore, key: ObjectKey, version_id: str
    ) -> None:
        self.client.delete_object(Bucket=key.bucket, Key=key.key, VersionId=version_id)


class TestS3ObjectStoreEtags:
    def test_lists_the_hex_md5_of_a_simple_upload_without_quotes(
        self, s3_client: S3Client
    ) -> None:
        s3_client.put_object(Bucket=BUCKET, Key=OCTOBER_2026_KEY.key, Body=CONTENT)

        (version,) = S3ObjectStore(s3_client).list_objects(INVENTORY)

        assert version.etag == hashlib.md5(CONTENT, usedforsecurity=False).hexdigest()

    def test_lists_and_reads_across_the_parts_of_a_multipart_upload(
        self, s3_client: S3Client
    ) -> None:
        upload_in_two_parts(s3_client, OCTOBER_2026_KEY, FIRST_PART, SECOND_PART)
        object_store = S3ObjectStore(s3_client)

        (version,) = object_store.list_objects(INVENTORY)
        data = object_store.open(version).read_range(len(FIRST_PART) - 2, 4)

        assert version.size == len(FIRST_PART) + len(SECOND_PART)
        assert version.etag.endswith("-2")
        assert data == FIRST_PART[-2:] + SECOND_PART[:2]


class TestS3ObjectStoreRoundTrips:
    @settings(max_examples=25, deadline=None)
    @given(relative_key=RELATIVE_KEYS, content=st.binary(min_size=1, max_size=64))
    def test_lists_and_reads_back_any_printable_key_verbatim(
        self, aws_session: boto3.Session, relative_key: str, content: bytes
    ) -> None:
        key = inventory_key(relative_key)
        with moto_s3_client(aws_session) as client:
            client.put_object(Bucket=key.bucket, Key=key.key, Body=content)
            object_store = S3ObjectStore(client)

            (version,) = object_store.list_objects(INVENTORY)
            data = object_store.open(version).read_range(0, version.size)

        assert version.key == key
        assert version.size == len(content)
        assert data == content

    @settings(max_examples=25, deadline=None)
    @given(content_and_range=content_with_valid_range())
    def test_reads_exactly_the_requested_slice_of_any_valid_range(
        self, aws_session: boto3.Session, content_and_range: tuple[bytes, int, int]
    ) -> None:
        content, offset, length = content_and_range
        with moto_s3_client(aws_session) as client:
            client.put_object(Bucket=BUCKET, Key=OCTOBER_2026_KEY.key, Body=content)
            object_store = S3ObjectStore(client)
            (version,) = object_store.list_objects(INVENTORY)

            data = object_store.open(version).read_range(offset, length)

        assert data == content[offset : offset + length]


class TestS3ObjectStoreOpen:
    def test_opens_a_version_without_calling_s3(self, stubbed_s3: StubbedS3) -> None:
        object_store = S3ObjectStore(stubbed_s3.client)

        source = object_store.open(PINNED_VERSION)

        assert isinstance(source, S3ByteSource)

    def test_describes_the_opened_version_by_object_key_size_and_etag(
        self, stubbed_s3: StubbedS3
    ) -> None:
        quoted = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), f'"{PINNED_ETAG}"')

        source = S3ObjectStore(stubbed_s3.client).open(quoted)

        assert source.key == OCTOBER_2026_KEY.key
        assert source.size == len(CONTENT)
        assert source.etag == PINNED_ETAG


class TestS3ByteSourceRequests:
    @pytest.mark.parametrize(
        ("offset", "length", "range_header"),
        [
            (0, 10, "bytes=0-9"),
            (0, 1, "bytes=0-0"),
            (2, 3, "bytes=2-4"),
            (9, 1, "bytes=9-9"),
            (5, 5, "bytes=5-9"),
        ],
    )
    def test_reads_the_range_pinned_to_the_quoted_etag(
        self,
        stubbed_s3: StubbedS3,
        offset: int,
        length: int,
        range_header: str,
    ) -> None:
        expected = CONTENT[offset : offset + length]
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": object_body(expected)},
            get_object_params(OCTOBER_2026_KEY, range_header, PINNED_ETAG),
        )
        source = S3ByteSource(stubbed_s3.client, PINNED_VERSION)

        data = source.read_range(offset, length)

        assert data == expected

    def test_pins_every_read_of_a_source_to_the_same_etag(
        self, stubbed_s3: StubbedS3
    ) -> None:
        for range_header, body in [("bytes=0-3", b"0123"), ("bytes=4-6", b"456")]:
            stubbed_s3.stubber.add_response(
                "get_object",
                {"Body": object_body(body)},
                get_object_params(OCTOBER_2026_KEY, range_header, PINNED_ETAG),
            )
        source = S3ByteSource(stubbed_s3.client, PINNED_VERSION)

        first = source.read_range(0, 4)
        second = source.read_range(4, 3)

        assert (first, second) == (b"0123", b"456")

    def test_requests_the_bucket_and_key_of_the_version_verbatim(
        self, stubbed_s3: StubbedS3
    ) -> None:
        version = ObjectVersion(ZURICH_KEY, len(CONTENT), PINNED_ETAG)
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": object_body(b"0123")},
            get_object_params(ZURICH_KEY, "bytes=0-3", PINNED_ETAG),
        )

        data = S3ByteSource(stubbed_s3.client, version).read_range(0, 4)

        assert data == b"0123"

    def test_requests_the_same_key_of_another_bucket_from_that_bucket(
        self, stubbed_s3: StubbedS3
    ) -> None:
        other_key = ObjectKey(OTHER_BUCKET, OCTOBER_2026_KEY.key)
        version = ObjectVersion(other_key, len(CONTENT), PINNED_ETAG)
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": object_body(b"01")},
            get_object_params(other_key, "bytes=0-1", PINNED_ETAG),
        )

        data = S3ByteSource(stubbed_s3.client, version).read_range(0, 2)

        assert data == b"01"

    def test_pins_a_version_given_with_quoted_etag_to_a_single_pair_of_quotes(
        self, stubbed_s3: StubbedS3
    ) -> None:
        quoted = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), f'"{PINNED_ETAG}"')
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": object_body(b"0123")},
            get_object_params(OCTOBER_2026_KEY, "bytes=0-3", PINNED_ETAG),
        )

        data = S3ByteSource(stubbed_s3.client, quoted).read_range(0, 4)

        assert data == b"0123"


class TestS3ByteSourceInvalidRanges:
    @pytest.mark.parametrize(
        ("offset", "length"),
        [(-1, 1), (0, 0), (0, -1), (5, 6), (10, 1), (0, 11), (11, 1)],
    )
    def test_rejects_a_range_outside_the_object_without_calling_s3(
        self, stubbed_s3: StubbedS3, offset: int, length: int
    ) -> None:
        source = S3ByteSource(stubbed_s3.client, PINNED_VERSION)

        with pytest.raises(InvalidByteRange):
            source.read_range(offset, length)

    @pytest.mark.parametrize(("offset", "length"), [(0, 1), (1, 1), (0, 0)])
    def test_rejects_every_range_of_an_empty_object_without_calling_s3(
        self, stubbed_s3: StubbedS3, offset: int, length: int
    ) -> None:
        empty = ObjectVersion(OCTOBER_2026_KEY, 0, PINNED_ETAG)
        source = S3ByteSource(stubbed_s3.client, empty)

        with pytest.raises(InvalidByteRange):
            source.read_range(offset, length)


class TestS3ByteSourceErrors:
    @pytest.mark.parametrize(
        ("error_code", "http_status"),
        [
            pytest.param("PreconditionFailed", 412, id="precondition-failed"),
            pytest.param("NoSuchKey", 404, id="no-such-key"),
            pytest.param("412", 412, id="bare-412"),
            pytest.param("404", 404, id="bare-404"),
        ],
    )
    def test_reports_a_generation_change_when_the_pinned_object_is_gone(
        self, stubbed_s3: StubbedS3, error_code: str, http_status: int
    ) -> None:
        stubbed_s3.stubber.add_client_error(
            "get_object",
            service_error_code=error_code,
            http_status_code=http_status,
            expected_params=get_object_params(
                OCTOBER_2026_KEY, "bytes=0-3", PINNED_ETAG
            ),
        )
        source = S3ByteSource(stubbed_s3.client, PINNED_VERSION)

        with pytest.raises(ObjectGenerationChanged) as raised:
            source.read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == PINNED_VERSION.generation

    @pytest.mark.parametrize(
        ("error_code", "http_status"),
        [("AccessDenied", 403), ("SlowDown", 503)],
    )
    def test_propagates_other_client_errors_unchanged(
        self, stubbed_s3: StubbedS3, error_code: str, http_status: int
    ) -> None:
        stubbed_s3.stubber.add_client_error(
            "get_object", service_error_code=error_code, http_status_code=http_status
        )
        source = S3ByteSource(stubbed_s3.client, PINNED_VERSION)

        with pytest.raises(ClientError) as raised:
            source.read_range(0, 4)

        assert raised.value.response["Error"]["Code"] == error_code


class TestS3ObjectStoreListObjectsRequests:
    def test_requests_the_bucket_and_prefix_of_the_location_without_a_delimiter(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {"IsTruncated": False, "Contents": []},
            list_objects_params(INVENTORY),
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY))

        assert listed == []

    def test_yields_each_summary_as_a_version_without_a_sequencer(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [
                    object_summary(OCTOBER_2026_KEY, 10, PINNED_ETAG),
                    object_summary(DIRECT_KEY, 0, OTHER_ETAG),
                ],
            },
            list_objects_params(INVENTORY),
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY))

        assert listed == [
            ObjectVersion(OCTOBER_2026_KEY, 10, PINNED_ETAG),
            ObjectVersion(DIRECT_KEY, 0, OTHER_ETAG),
        ]
        assert [version.etag for version in listed] == [PINNED_ETAG, OTHER_ETAG]
        assert [version.sequencer for version in listed] == [None, None]

    def test_yields_nothing_for_a_page_without_contents(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {"IsTruncated": False, "KeyCount": 0},
            list_objects_params(INVENTORY),
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY))

        assert listed == []

    def test_lists_an_etag_that_arrives_without_quotes_as_it_is(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [
                    {"Key": OCTOBER_2026_KEY.key, "Size": 10, "ETag": PINNED_ETAG}
                ],
            },
            list_objects_params(INVENTORY),
        )

        (version,) = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        assert version.etag == PINNED_ETAG

    def test_lists_the_objects_of_the_bucket_of_the_location(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [object_summary(OTHER_BUCKET_KEY, 10, PINNED_ETAG)],
            },
            list_objects_params(OTHER_BUCKET_INVENTORY),
        )

        (version,) = S3ObjectStore(stubbed_s3.client).list_objects(
            OTHER_BUCKET_INVENTORY
        )

        assert version.key == OTHER_BUCKET_KEY

    def test_follows_the_continuation_token_to_the_next_page(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": FIRST_TOKEN,
                "Contents": [object_summary(OCTOBER_2026_KEY, 10, PINNED_ETAG)],
            },
            list_objects_params(INVENTORY),
        )
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [object_summary(DIRECT_KEY, 10, OTHER_ETAG)],
            },
            {**list_objects_params(INVENTORY), "ContinuationToken": FIRST_TOKEN},
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY))

        assert [version.key for version in listed] == [OCTOBER_2026_KEY, DIRECT_KEY]

    def test_makes_no_request_before_the_first_item_is_taken(
        self, stubbed_s3: StubbedS3
    ) -> None:
        listing = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_issues_exactly_one_request_when_only_the_first_item_is_taken(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": FIRST_TOKEN,
                "Contents": [
                    object_summary(OCTOBER_2026_KEY, 10, PINNED_ETAG),
                    object_summary(OCTOBER_2026_OTHER_KEY, 10, OTHER_ETAG),
                ],
            },
            list_objects_params(INVENTORY),
        )
        listing = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        first = next(listing)

        assert first.key == OCTOBER_2026_KEY

    def test_requests_no_further_page_once_the_consumer_stops_taking_items(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": FIRST_TOKEN,
                "Contents": [object_summary(OCTOBER_2026_KEY, 10, PINNED_ETAG)],
            },
            list_objects_params(INVENTORY),
        )
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": SECOND_TOKEN,
                "Contents": [
                    object_summary(OCTOBER_2026_OTHER_KEY, 10, OTHER_ETAG),
                    object_summary(DIRECT_KEY, 10, PINNED_ETAG),
                ],
            },
            {**list_objects_params(INVENTORY), "ContinuationToken": FIRST_TOKEN},
        )
        listing = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        taken = list(islice(listing, 3))

        assert [version.key for version in taken] == [
            OCTOBER_2026_KEY,
            OCTOBER_2026_OTHER_KEY,
            DIRECT_KEY,
        ]


class TestS3ObjectStoreListPrefixesRequests:
    def test_requests_the_location_with_the_slash_delimiter(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {"IsTruncated": False},
            list_prefixes_params(INVENTORY),
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY))

        assert listed == []

    def test_yields_the_common_prefixes_as_locations_of_the_same_bucket(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "CommonPrefixes": [
                    prefix_summary(YEAR_2025),
                    prefix_summary(YEAR_2026),
                ],
            },
            list_prefixes_params(INVENTORY),
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY))

        assert listed == [YEAR_2025, YEAR_2026]

    def test_does_not_yield_objects_directly_under_the_location(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [object_summary(DIRECT_KEY, 10, PINNED_ETAG)],
                "CommonPrefixes": [prefix_summary(YEAR_2026)],
            },
            list_prefixes_params(INVENTORY),
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY))

        assert listed == [YEAR_2026]

    def test_follows_the_continuation_token_to_the_next_page(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": FIRST_TOKEN,
                "CommonPrefixes": [prefix_summary(YEAR_2025)],
            },
            list_prefixes_params(INVENTORY),
        )
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {"IsTruncated": False, "CommonPrefixes": [prefix_summary(YEAR_2026)]},
            {**list_prefixes_params(INVENTORY), "ContinuationToken": FIRST_TOKEN},
        )

        listed = list(S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY))

        assert listed == [YEAR_2025, YEAR_2026]

    def test_makes_no_request_before_the_first_item_is_taken(
        self, stubbed_s3: StubbedS3
    ) -> None:
        listing = S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_issues_exactly_one_request_when_only_the_first_item_is_taken(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": FIRST_TOKEN,
                "CommonPrefixes": [
                    prefix_summary(YEAR_2025),
                    prefix_summary(YEAR_2026),
                ],
            },
            list_prefixes_params(INVENTORY),
        )
        listing = S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY)

        first = next(listing)

        assert first == YEAR_2025

    def test_requests_no_further_page_once_the_consumer_stops_taking_items(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": FIRST_TOKEN,
                "CommonPrefixes": [prefix_summary(YEAR_2025)],
            },
            list_prefixes_params(INVENTORY),
        )
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": True,
                "NextContinuationToken": SECOND_TOKEN,
                "CommonPrefixes": [
                    prefix_summary(YEAR_2026),
                    prefix_summary(ZURICH),
                ],
            },
            {**list_prefixes_params(INVENTORY), "ContinuationToken": FIRST_TOKEN},
        )
        listing = S3ObjectStore(stubbed_s3.client).list_prefixes(INVENTORY)

        taken = list(islice(listing, 3))

        assert taken == [YEAR_2025, YEAR_2026, ZURICH]

    def test_yields_the_common_prefixes_as_locations_of_the_bucket_of_the_location(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {"IsTruncated": False, "CommonPrefixes": [prefix_summary(YEAR_2026)]},
            list_prefixes_params(OTHER_BUCKET_INVENTORY),
        )

        listed = list(
            S3ObjectStore(stubbed_s3.client).list_prefixes(OTHER_BUCKET_INVENTORY)
        )

        assert listed == [S3Location(OTHER_BUCKET, YEAR_2026.prefix)]


class TestS3ObjectStoreHeadRequests:
    @pytest.mark.parametrize(
        ("version", "with_checksum", "expected_params"), HEAD_REQUESTS
    )
    def test_pins_the_head_to_the_version_id_or_else_the_quoted_etag_never_both(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        with_checksum: bool,
        expected_params: dict[str, str],
    ) -> None:
        stubbed_s3.stubber.add_response("head_object", head_response(), expected_params)

        described = S3ObjectStore(stubbed_s3.client).head(
            version, with_checksum=with_checksum
        )

        assert described.etag == PINNED_ETAG


class TestS3ObjectStoreHeadResponses:
    def test_describes_the_stored_object_and_keeps_the_sequencer_of_the_argument(
        self, stubbed_s3: StubbedS3
    ) -> None:
        argument = ObjectVersion(
            OCTOBER_2026_KEY,
            1,
            OTHER_ETAG,
            sequencer=SEQUENCER,
            version_id=VERSION_ID,
        )
        stubbed_s3.stubber.add_response(
            "head_object",
            head_response(VersionId=VERSION_ID),
            object_params(VERSION_ID_PIN),
        )

        described = S3ObjectStore(stubbed_s3.client).head(argument)

        assert described.key == OCTOBER_2026_KEY
        assert described.size == len(CONTENT)
        assert described.etag == PINNED_ETAG
        assert described.sequencer == SEQUENCER
        assert described.version_id == VERSION_ID

    def test_treats_a_null_version_id_in_the_response_as_no_version_id(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "head_object",
            head_response(VersionId="null"),
            object_params(ETAG_PIN),
        )

        described = S3ObjectStore(stubbed_s3.client).head(PINNED_VERSION)

        assert described.version_id is None
        assert described.generation == f"e:{PINNED_ETAG}"

    @pytest.mark.parametrize(("checksum_fields", "expected"), CHECKSUM_RESPONSES)
    def test_keeps_the_sha256_text_verbatim_and_types_it_by_the_response(
        self,
        stubbed_s3: StubbedS3,
        checksum_fields: dict[str, str],
        expected: ObjectChecksum,
    ) -> None:
        stubbed_s3.stubber.add_response(
            "head_object",
            head_response(**checksum_fields),
            {**object_params(ETAG_PIN), **CHECKSUM_MODE},
        )

        described = S3ObjectStore(stubbed_s3.client).head(
            PINNED_VERSION, with_checksum=True
        )

        assert described.checksum == expected
        assert described.generation == f"s:sha256:{expected.sha256}"

    @pytest.mark.parametrize("checksum_fields", MALFORMED_CHECKSUM_RESPONSES)
    def test_treats_a_malformed_checksum_as_missing(
        self, stubbed_s3: StubbedS3, checksum_fields: dict[str, str]
    ) -> None:
        stubbed_s3.stubber.add_response(
            "head_object",
            head_response(**checksum_fields),
            {**object_params(ETAG_PIN), **CHECKSUM_MODE},
        )

        described = S3ObjectStore(stubbed_s3.client).head(
            PINNED_VERSION, with_checksum=True
        )

        assert described.checksum is None
        assert described.etag == PINNED_ETAG
        assert described.generation == f"e:{PINNED_ETAG}"


class TestS3ObjectStoreListedLastModified:
    def test_lists_each_object_with_the_last_modified_of_its_own_summary(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [
                    dated_object_summary(
                        OCTOBER_2026_KEY, 10, PINNED_ETAG, LAST_MODIFIED
                    ),
                    dated_object_summary(
                        DIRECT_KEY, 10, OTHER_ETAG, NEWER_LAST_MODIFIED
                    ),
                ],
            },
            list_objects_params(INVENTORY),
        )

        first, second = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        assert_whole_second_utc(first.last_modified, LAST_MODIFIED)
        assert_whole_second_utc(second.last_modified, NEWER_LAST_MODIFIED)

    @pytest.mark.parametrize("microsecond", [1, 500_000, 999_999])
    def test_truncates_a_sub_second_last_modified_to_whole_seconds(
        self, stubbed_s3: StubbedS3, microsecond: int
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [
                    dated_object_summary(
                        OCTOBER_2026_KEY,
                        10,
                        PINNED_ETAG,
                        LAST_MODIFIED.replace(microsecond=microsecond),
                    )
                ],
            },
            list_objects_params(INVENTORY),
        )

        (version,) = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        assert_whole_second_utc(version.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize("offset", UTC_OFFSETS)
    def test_converts_a_last_modified_in_another_offset_to_utc(
        self, stubbed_s3: StubbedS3, offset: timedelta
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [
                    dated_object_summary(
                        OCTOBER_2026_KEY,
                        10,
                        PINNED_ETAG,
                        LAST_MODIFIED.astimezone(timezone(offset)),
                    )
                ],
            },
            list_objects_params(INVENTORY),
        )

        (version,) = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        assert_whole_second_utc(version.last_modified, LAST_MODIFIED)

    def test_lists_no_last_modified_for_a_summary_without_one(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "list_objects_v2",
            {
                "IsTruncated": False,
                "Contents": [
                    dated_object_summary(
                        OCTOBER_2026_KEY, 10, PINNED_ETAG, LAST_MODIFIED
                    ),
                    object_summary(DIRECT_KEY, 10, OTHER_ETAG),
                ],
            },
            list_objects_params(INVENTORY),
        )

        dated, undated = S3ObjectStore(stubbed_s3.client).list_objects(INVENTORY)

        assert_whole_second_utc(dated.last_modified, LAST_MODIFIED)
        assert undated.last_modified is None


class TestS3ObjectStoreHeadLastModified:
    @pytest.mark.parametrize(
        ("version", "with_checksum", "expected_params"), HEAD_REQUESTS
    )
    def test_reports_the_last_modified_of_the_head_response_whatever_the_argument_carried(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        with_checksum: bool,
        expected_params: dict[str, str],
    ) -> None:
        stubbed_s3.stubber.add_response(
            "head_object", head_response(LastModified=LAST_MODIFIED), expected_params
        )
        argument = replace(version, last_modified=EARLIER_LAST_MODIFIED)

        described = S3ObjectStore(stubbed_s3.client).head(
            argument, with_checksum=with_checksum
        )

        assert_whole_second_utc(described.last_modified, LAST_MODIFIED)

    def test_reports_the_head_last_modified_and_keeps_the_sequencer_of_the_argument(
        self, stubbed_s3: StubbedS3
    ) -> None:
        argument = ObjectVersion(
            OCTOBER_2026_KEY,
            1,
            OTHER_ETAG,
            sequencer=SEQUENCER,
            version_id=VERSION_ID,
            last_modified=EARLIER_LAST_MODIFIED,
        )
        stubbed_s3.stubber.add_response(
            "head_object",
            head_response(VersionId=VERSION_ID, LastModified=LAST_MODIFIED),
            object_params(VERSION_ID_PIN),
        )

        described = S3ObjectStore(stubbed_s3.client).head(argument)

        assert described.sequencer == SEQUENCER
        assert_whole_second_utc(described.last_modified, LAST_MODIFIED)

    def test_truncates_and_converts_the_head_last_modified(
        self, stubbed_s3: StubbedS3
    ) -> None:
        sub_second_in_another_offset = LAST_MODIFIED.replace(
            microsecond=999_999
        ).astimezone(timezone(timedelta(hours=5, minutes=45)))
        stubbed_s3.stubber.add_response(
            "head_object",
            head_response(LastModified=sub_second_in_another_offset),
            object_params(ETAG_PIN),
        )

        described = S3ObjectStore(stubbed_s3.client).head(PINNED_VERSION)

        assert_whole_second_utc(described.last_modified, LAST_MODIFIED)

    def test_reports_no_last_modified_when_the_head_response_has_none(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "head_object", head_response(), object_params(ETAG_PIN)
        )
        argument = replace(PINNED_VERSION, last_modified=EARLIER_LAST_MODIFIED)

        described = S3ObjectStore(stubbed_s3.client).head(argument)

        assert described.last_modified is None


class TestS3ByteSourceVersionIdRequests:
    def test_reads_the_range_pinned_to_the_version_id_and_not_to_the_etag(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": object_body(CONTENT[2:5])},
            ranged_object_params(VERSION_ID_PIN, "bytes=2-4"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(VERSION_ID_PINNED_VERSION)

        data = source.read_range(2, 3)

        assert data == CONTENT[2:5]

    def test_pins_every_read_of_a_source_to_the_same_version_id(
        self, stubbed_s3: StubbedS3
    ) -> None:
        for range_header, body in [("bytes=0-3", b"0123"), ("bytes=4-6", b"456")]:
            stubbed_s3.stubber.add_response(
                "get_object",
                {"Body": object_body(body)},
                ranged_object_params(VERSION_ID_PIN, range_header),
            )
        source = S3ObjectStore(stubbed_s3.client).open(VERSION_ID_PINNED_VERSION)

        first = source.read_range(0, 4)
        second = source.read_range(4, 3)

        assert (first, second) == (b"0123", b"456")


class TestS3ObjectStoreGenerationChangeErrors:
    @pytest.mark.parametrize(("error_code", "http_status"), GONE_OR_CHANGED_ERRORS)
    def test_head_by_etag_reports_a_generation_change_when_the_object_is_gone_or_changed(
        self, stubbed_s3: StubbedS3, error_code: str, http_status: int
    ) -> None:
        add_client_error(
            stubbed_s3,
            "head_object",
            error_code,
            http_status,
            object_params(ETAG_PIN),
        )

        with pytest.raises(ObjectGenerationChanged) as raised:
            S3ObjectStore(stubbed_s3.client).head(PINNED_VERSION)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == PINNED_VERSION.generation

    @pytest.mark.parametrize(("error_code", "http_status"), HEAD_VERSION_ID_ERRORS)
    def test_head_by_version_id_reports_a_generation_change_when_the_version_is_unavailable(
        self, stubbed_s3: StubbedS3, error_code: str, http_status: int
    ) -> None:
        add_client_error(
            stubbed_s3,
            "head_object",
            error_code,
            http_status,
            object_params(VERSION_ID_PIN),
        )

        with pytest.raises(ObjectGenerationChanged) as raised:
            S3ObjectStore(stubbed_s3.client).head(VERSION_ID_PINNED_VERSION)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == VERSION_ID_PINNED_VERSION.generation

    @pytest.mark.parametrize(
        ("error_code", "http_status"), UNAVAILABLE_VERSION_ID_ERRORS
    )
    def test_read_by_version_id_reports_a_generation_change_when_the_version_is_unavailable(
        self, stubbed_s3: StubbedS3, error_code: str, http_status: int
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            error_code,
            http_status,
            ranged_object_params(VERSION_ID_PIN, "bytes=0-3"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(VERSION_ID_PINNED_VERSION)

        with pytest.raises(ObjectGenerationChanged) as raised:
            source.read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == VERSION_ID_PINNED_VERSION.generation


class TestS3ObjectStoreRemovalMapping:
    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    @pytest.mark.parametrize("error_code", GET_REMOVAL_ERROR_CODES)
    def test_read_reports_a_removal_when_s3_cannot_find_the_pinned_object(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        pin: dict[str, str],
        error_code: str,
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            error_code,
            404,
            ranged_object_params(pin, "bytes=0-3"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(version)

        with pytest.raises(ObjectRemoved) as raised:
            source.read_range(0, 4)

        assert_reported_for(raised.value, version, error_code)

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    @pytest.mark.parametrize("error_code", HEAD_REMOVAL_ERROR_CODES)
    def test_head_reports_a_removal_when_s3_cannot_find_the_pinned_object(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        pin: dict[str, str],
        error_code: str,
    ) -> None:
        add_client_error(stubbed_s3, "head_object", error_code, 404, object_params(pin))

        with pytest.raises(ObjectRemoved) as raised:
            S3ObjectStore(stubbed_s3.client).head(version)

        assert_reported_for(raised.value, version, error_code)


class TestS3ObjectStoreGenerationChangesStayGenerationChanges:
    def test_read_reports_a_generation_change_when_the_etag_precondition_fails(
        self, stubbed_s3: StubbedS3
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            "PreconditionFailed",
            412,
            ranged_object_params(ETAG_PIN, "bytes=0-3"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(PINNED_VERSION)

        with pytest.raises(ObjectGenerationChanged) as raised:
            source.read_range(0, 4)

        assert_reported_for(raised.value, PINNED_VERSION, "PreconditionFailed")

    def test_head_reports_a_generation_change_when_the_etag_precondition_fails(
        self, stubbed_s3: StubbedS3
    ) -> None:
        add_client_error(stubbed_s3, "head_object", "412", 412, object_params(ETAG_PIN))

        with pytest.raises(ObjectGenerationChanged) as raised:
            S3ObjectStore(stubbed_s3.client).head(PINNED_VERSION)

        assert_reported_for(raised.value, PINNED_VERSION, "412")

    def test_read_reports_a_generation_change_when_the_version_id_is_invalid(
        self, stubbed_s3: StubbedS3
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            "InvalidArgument",
            400,
            ranged_object_params(VERSION_ID_PIN, "bytes=0-3"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(VERSION_ID_PINNED_VERSION)

        with pytest.raises(ObjectGenerationChanged) as raised:
            source.read_range(0, 4)

        assert_reported_for(raised.value, VERSION_ID_PINNED_VERSION, "InvalidArgument")

    def test_head_reports_a_generation_change_when_the_version_id_is_invalid(
        self, stubbed_s3: StubbedS3
    ) -> None:
        add_client_error(
            stubbed_s3,
            "head_object",
            "InvalidArgument",
            400,
            object_params(VERSION_ID_PIN),
        )

        with pytest.raises(ObjectGenerationChanged) as raised:
            S3ObjectStore(stubbed_s3.client).head(VERSION_ID_PINNED_VERSION)

        assert_reported_for(raised.value, VERSION_ID_PINNED_VERSION, "InvalidArgument")


class TestS3ByteSourceLastModified:
    @pytest.mark.parametrize("version", PINNED_VERSIONS)
    def test_is_unknown_before_any_read(
        self, stubbed_s3: StubbedS3, version: ObjectVersion
    ) -> None:
        source = S3ObjectStore(stubbed_s3.client).open(version)

        assert source.last_modified is None

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_holds_the_last_modified_of_the_first_successful_read(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read(stubbed_s3, pin, "bytes=2-4", CONTENT[2:5], LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)

        source.read_range(2, 3)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize("microsecond", [1, 500_000, 999_999])
    def test_truncates_a_sub_second_last_modified_to_whole_seconds(
        self, stubbed_s3: StubbedS3, microsecond: int
    ) -> None:
        add_ranged_read(
            stubbed_s3,
            ETAG_PIN,
            "bytes=0-3",
            CONTENT[0:4],
            LAST_MODIFIED.replace(microsecond=microsecond),
        )
        source = S3ObjectStore(stubbed_s3.client).open(PINNED_VERSION)

        source.read_range(0, 4)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize("offset", UTC_OFFSETS)
    def test_converts_a_last_modified_in_another_offset_to_utc(
        self, stubbed_s3: StubbedS3, offset: timedelta
    ) -> None:
        add_ranged_read(
            stubbed_s3,
            ETAG_PIN,
            "bytes=0-3",
            CONTENT[0:4],
            LAST_MODIFIED.astimezone(timezone(offset)),
        )
        source = S3ObjectStore(stubbed_s3.client).open(PINNED_VERSION)

        source.read_range(0, 4)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_keeps_the_first_last_modified_when_an_identical_rewrite_returns_a_newer_one(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        add_ranged_read(stubbed_s3, pin, "bytes=4-6", b"456", NEWER_LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)

        source.read_range(0, 4)
        source.read_range(4, 3)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize("version", PINNED_VERSIONS)
    def test_is_unknown_after_a_range_outside_the_object(
        self, stubbed_s3: StubbedS3, version: ObjectVersion
    ) -> None:
        source = S3ObjectStore(stubbed_s3.client).open(version)

        with pytest.raises(InvalidByteRange):
            source.read_range(0, len(CONTENT) + 1)

        assert source.last_modified is None

    @pytest.mark.parametrize(
        ("error_code", "http_status"), UNAVAILABLE_VERSION_ID_ERRORS
    )
    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_unknown_after_a_generation_change(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        pin: dict[str, str],
        error_code: str,
        http_status: int,
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            error_code,
            http_status,
            ranged_object_params(pin, "bytes=0-3"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(version)

        with pytest.raises(ObjectGenerationChanged):
            source.read_range(0, 4)

        assert source.last_modified is None

    @pytest.mark.parametrize(
        ("error_code", "http_status"), [("AccessDenied", 403), ("SlowDown", 503)]
    )
    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_unknown_after_a_propagated_client_error(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        pin: dict[str, str],
        error_code: str,
        http_status: int,
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            error_code,
            http_status,
            ranged_object_params(pin, "bytes=0-3"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(version)

        with pytest.raises(ClientError):
            source.read_range(0, 4)

        assert source.last_modified is None

    @pytest.mark.parametrize(
        ("error_code", "http_status", "expected_error"), FAILED_READS
    )
    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_set_by_a_successful_read_that_follows_a_failed_one(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        pin: dict[str, str],
        error_code: str,
        http_status: int,
        expected_error: type[Exception],
    ) -> None:
        add_client_error(
            stubbed_s3,
            "get_object",
            error_code,
            http_status,
            ranged_object_params(pin, "bytes=0-3"),
        )
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)
        with pytest.raises(expected_error):
            source.read_range(0, 4)

        source.read_range(0, 4)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_set_by_a_successful_read_that_follows_an_invalid_range(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)
        with pytest.raises(InvalidByteRange):
            source.read_range(-1, 4)

        source.read_range(0, 4)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize(
        ("error_code", "http_status", "expected_error"), FAILED_READS
    )
    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_keeps_the_last_modified_when_a_later_read_fails(
        self,
        stubbed_s3: StubbedS3,
        version: ObjectVersion,
        pin: dict[str, str],
        error_code: str,
        http_status: int,
        expected_error: type[Exception],
    ) -> None:
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        add_client_error(
            stubbed_s3,
            "get_object",
            error_code,
            http_status,
            ranged_object_params(pin, "bytes=4-6"),
        )
        source = S3ObjectStore(stubbed_s3.client).open(version)
        source.read_range(0, 4)

        with pytest.raises(expected_error):
            source.read_range(4, 3)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_stays_unknown_when_the_response_carries_no_last_modified(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read_without_last_modified(stubbed_s3, pin, "bytes=0-3", b"0123")
        source = S3ObjectStore(stubbed_s3.client).open(version)

        data = source.read_range(0, 4)

        assert data == b"0123"
        assert source.last_modified is None

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_stays_unknown_when_a_later_read_carries_a_last_modified_the_first_lacked(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read_without_last_modified(stubbed_s3, pin, "bytes=0-3", b"0123")
        add_ranged_read(stubbed_s3, pin, "bytes=4-6", b"456", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)

        source.read_range(0, 4)
        source.read_range(4, 3)

        assert source.last_modified is None

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_stays_unknown_when_an_identical_read_carries_a_last_modified_the_first_lacked(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read_without_last_modified(stubbed_s3, pin, "bytes=0-3", b"0123")
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)

        source.read_range(0, 4)
        source.read_range(0, 4)

        assert source.last_modified is None

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_keeps_the_first_last_modified_when_a_later_response_carries_none(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        add_ranged_read_without_last_modified(stubbed_s3, pin, "bytes=4-6", b"456")
        source = S3ObjectStore(stubbed_s3.client).open(version)

        source.read_range(0, 4)
        source.read_range(4, 3)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_set_by_a_read_that_follows_a_failed_body_of_a_response_without_last_modified(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": InterruptedBody()},
            ranged_object_params(pin, "bytes=0-3"),
        )
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)
        with pytest.raises(BodyReadInterrupted):
            source.read_range(0, 4)

        source.read_range(0, 4)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_unknown_after_a_body_that_fails_while_being_read(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_interrupted_read(stubbed_s3, pin, "bytes=0-3", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)

        with pytest.raises(BodyReadInterrupted):
            source.read_range(0, 4)

        assert source.last_modified is None

    @pytest.mark.parametrize(("version", "pin"), PINNED_VERSIONS_WITH_PINS)
    def test_is_set_from_the_read_that_follows_a_body_that_failed_while_being_read(
        self, stubbed_s3: StubbedS3, version: ObjectVersion, pin: dict[str, str]
    ) -> None:
        add_interrupted_read(stubbed_s3, pin, "bytes=0-3", NEWER_LAST_MODIFIED)
        add_ranged_read(stubbed_s3, pin, "bytes=0-3", b"0123", LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(version)
        with pytest.raises(BodyReadInterrupted):
            source.read_range(0, 4)

        source.read_range(0, 4)

        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)

    def test_is_tracked_separately_for_each_source(self, stubbed_s3: StubbedS3) -> None:
        add_ranged_read(stubbed_s3, ETAG_PIN, "bytes=0-3", b"0123", LAST_MODIFIED)
        object_store = S3ObjectStore(stubbed_s3.client)
        read_source = object_store.open(PINNED_VERSION)
        unread_source = object_store.open(PINNED_VERSION)

        read_source.read_range(0, 4)

        assert_whole_second_utc(read_source.last_modified, LAST_MODIFIED)
        assert unread_source.last_modified is None

    def test_cannot_be_assigned(self, stubbed_s3: StubbedS3) -> None:
        source = S3ObjectStore(stubbed_s3.client).open(PINNED_VERSION)

        with pytest.raises(AttributeError):
            source.__setattr__("last_modified", LAST_MODIFIED)

        assert source.last_modified is None

    def test_matches_the_head_last_modified_of_the_object_truncated_to_whole_seconds(
        self, s3_client: S3Client
    ) -> None:
        s3_client.put_object(Bucket=BUCKET, Key=OCTOBER_2026_KEY.key, Body=CONTENT)
        object_store = S3ObjectStore(s3_client)
        (version,) = object_store.list_objects(INVENTORY)
        source = object_store.open(version)
        stored_last_modified = s3_client.head_object(
            Bucket=BUCKET, Key=OCTOBER_2026_KEY.key
        )["LastModified"]

        source.read_range(0, version.size)

        assert_whole_second_utc(
            source.last_modified,
            stored_last_modified.astimezone(UTC).replace(microsecond=0),
        )


class TestS3ByteSourceLastModifiedConcurrency:
    def test_never_changes_a_value_it_exposed_while_reads_overlap(
        self, stubbed_s3: StubbedS3
    ) -> None:
        gate = ConversionGate(Event(), Event())
        add_ranged_read(
            stubbed_s3,
            ETAG_PIN,
            "bytes=0-3",
            b"0123",
            last_modified_held_during_conversion(gate, LAST_MODIFIED),
        )
        add_ranged_read(stubbed_s3, ETAG_PIN, "bytes=4-6", b"456", NEWER_LAST_MODIFIED)
        source = S3ObjectStore(stubbed_s3.client).open(PINNED_VERSION)
        first_reader = Thread(target=source.read_range, args=(0, 4))
        second_reader = Thread(target=source.read_range, args=(4, 3))

        first_reader.start()
        assert gate.entered.wait(GATE_TIMEOUT_SECONDS)
        second_reader.start()
        second_reader.join(SECOND_READER_GRACE_SECONDS)
        exposed_meanwhile = source.last_modified
        gate.released.set()
        first_reader.join(GATE_TIMEOUT_SECONDS)
        second_reader.join(GATE_TIMEOUT_SECONDS)

        assert exposed_meanwhile in (None, source.last_modified)
        assert_whole_second_utc(source.last_modified, LAST_MODIFIED)
