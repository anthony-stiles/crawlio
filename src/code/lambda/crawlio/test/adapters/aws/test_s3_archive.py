from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO

import boto3
import pytest
from botocore.exceptions import ClientError, ParamValidationError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from crawlio.adapters.aws.s3_archive import S3Archive
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.domain.identity import IdentityError
from crawlio.domain.layout import S3Location
from crawlio.ports.archive import (
    Archive,
    ArchivedObjectNotFound,
    ArchiveUnavailable,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from moto import mock_aws
from mypy_boto3_s3 import S3Client

from ...contracts.archive_contract import (
    ARCHIVE_LOCATION,
    FIRST_PAYLOAD,
    RESERVED_URI,
    SECOND_PAYLOAD,
    SNAPSHOT_NAME,
    SNAPSHOT_URI,
    ArchiveContract,
)

LAKE_BUCKET = "example-lake"
ARCHIVE_BUCKET = "example-archive"
EARLIER_ARCHIVE_LOCATION = S3Location(ARCHIVE_BUCKET, "crawlio/earlier/")
BUCKET_ROOT_ARCHIVE_LOCATION = S3Location(ARCHIVE_BUCKET, "")
ARCHIVE_ROOTS = [
    pytest.param(ARCHIVE_LOCATION, id="prefixed-root"),
    pytest.param(EARLIER_ARCHIVE_LOCATION, id="root-in-another-bucket"),
    pytest.param(BUCKET_ROOT_ARCHIVE_LOCATION, id="bucket-root"),
]
BLANK_NAMES = [
    pytest.param("", id="empty"),
    pytest.param("  ", id="spaces"),
    pytest.param("\t\n", id="tab-and-newline"),
]
SNAPSHOT_KEY = "crawlio/archive/snapshots/example_db/inventory/change-1.json.gz"
RESERVED_KEY = (
    "crawlio/archive/snapshots/example_db/zürich inventory/change 1+2%.json.gz"
)
URI_DELIMITER_NAME = "odd?name#fragment.json.gz"
URI_DELIMITER_KEY = "crawlio/archive/odd?name#fragment.json.gz"
URI_DELIMITER_URI = "s3://example-lake/crawlio/archive/odd?name#fragment.json.gz"
EARLIER_URI = "s3://example-archive/crawlio/earlier/change-1.json.gz"
EARLIER_KEY = "crawlio/earlier/change-1.json.gz"
MISSING_BUCKET = "example-missing"
MISSING_BUCKET_LOCATION = S3Location(MISSING_BUCKET, "crawlio/archive/")
MISSING_BUCKET_SNAPSHOT_URI = f"s3://{MISSING_BUCKET}/{SNAPSHOT_KEY}"
NOT_AN_S3_OBJECT_URIS = [
    pytest.param("", id="empty"),
    pytest.param("snapshots/change-1.json.gz", id="relative-path"),
    pytest.param("https://example-lake/crawlio/archive/a.json.gz", id="https"),
    pytest.param("s3://", id="nothing-after-the-scheme"),
    pytest.param("s3:///crawlio/archive/a.json.gz", id="empty-bucket"),
    pytest.param("s3://example-lake", id="bucket-without-key"),
    pytest.param("s3://example-lake/", id="bucket-with-empty-key"),
    pytest.param("s3:/example-lake/crawlio/archive/a.json.gz", id="single-slash"),
    pytest.param("s3a://example-lake/crawlio/archive/a.json.gz", id="s3a-scheme"),
]
BUCKET_NAME_URIS_BOTOCORE_REJECTS = [
    pytest.param("s3://bad bucket/crawlio/archive/a.json.gz", id="space"),
    pytest.param("s3://café/crawlio/archive/a.json.gz", id="non-ascii"),
    pytest.param("s3://bucket#fragment/crawlio/archive/a.json.gz", id="fragment"),
    pytest.param("s3://bucket?query/crawlio/archive/a.json.gz", id="query"),
    pytest.param("s3:// /crawlio/archive/a.json.gz", id="blank"),
]
PRINTABLE_CHARACTERS = st.one_of(
    st.characters(categories=("L", "N", "P", "S")),
    st.sampled_from(" +%"),
)
ARCHIVE_NAMES = st.text(PRINTABLE_CHARACTERS, min_size=1, max_size=40).filter(
    lambda text: not text.startswith("/")
)
TEXT_WITHOUT_AN_S3_SCHEME = st.text(max_size=40).filter(
    lambda text: "s3://" not in text.lower()
)


@dataclass(frozen=True, slots=True)
class StubbedS3:
    client: S3Client
    stubber: Stubber


@contextmanager
def moto_s3_client(session: boto3.Session) -> Iterator[S3Client]:
    with mock_aws():
        client = session.client("s3")
        client.create_bucket(Bucket=LAKE_BUCKET)
        client.create_bucket(Bucket=ARCHIVE_BUCKET)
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


def stored_keys(client: S3Client, bucket: str) -> list[str]:
    listing = client.list_objects_v2(Bucket=bucket)

    return [item["Key"] for item in listing.get("Contents", [])]


class TestS3Archive(ArchiveContract):
    @pytest.fixture
    def archive(self, s3_client: S3Client) -> Archive:
        return S3Archive(s3_client, ARCHIVE_LOCATION)


class TestS3ArchiveStorage:
    @pytest.mark.parametrize("root", ARCHIVE_ROOTS)
    def test_put_stores_the_payload_under_the_root_bucket_and_prefix(
        self, s3_client: S3Client, root: S3Location
    ) -> None:
        archive = S3Archive(s3_client, root)

        uri = archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        stored = s3_client.get_object(
            Bucket=root.bucket, Key=root.prefix + SNAPSHOT_NAME
        )
        assert stored["Body"].read() == FIRST_PAYLOAD
        assert uri == f"s3://{root.bucket}/{root.prefix}{SNAPSHOT_NAME}"

    def test_get_reads_a_payload_archived_under_an_earlier_root_after_the_archive_moved(
        self, s3_client: S3Client
    ) -> None:
        earlier_uri = S3Archive(s3_client, EARLIER_ARCHIVE_LOCATION).put(
            SNAPSHOT_NAME, FIRST_PAYLOAD
        )
        moved_archive = S3Archive(s3_client, ARCHIVE_LOCATION)

        payload = moved_archive.get(earlier_uri)

        assert payload == FIRST_PAYLOAD

    def test_get_reads_an_object_that_another_writer_stored_outside_the_root(
        self, s3_client: S3Client
    ) -> None:
        s3_client.put_object(
            Bucket=ARCHIVE_BUCKET, Key=EARLIER_KEY, Body=SECOND_PAYLOAD
        )
        archive = S3Archive(s3_client, ARCHIVE_LOCATION)

        payload = archive.get(EARLIER_URI)

        assert payload == SECOND_PAYLOAD


class TestS3ArchivePutOfABlankName:
    @pytest.mark.parametrize("name", BLANK_NAMES)
    def test_rejects_a_blank_name_on_a_bucket_root_and_writes_nothing(
        self, s3_client: S3Client, name: str
    ) -> None:
        archive = S3Archive(s3_client, BUCKET_ROOT_ARCHIVE_LOCATION)

        with pytest.raises(IdentityError):
            archive.put(name, FIRST_PAYLOAD)

        assert stored_keys(s3_client, ARCHIVE_BUCKET) == []

    @pytest.mark.parametrize("name", BLANK_NAMES)
    def test_stores_a_blank_name_under_a_prefix_exactly_like_the_in_memory_archive(
        self, s3_client: S3Client, name: str
    ) -> None:
        expected_uri = InMemoryArchive(ARCHIVE_LOCATION).put(name, FIRST_PAYLOAD)
        archive = S3Archive(s3_client, ARCHIVE_LOCATION)

        uri = archive.put(name, FIRST_PAYLOAD)

        assert uri == expected_uri
        assert stored_keys(s3_client, LAKE_BUCKET) == [ARCHIVE_LOCATION.prefix + name]
        assert archive.get(uri) == FIRST_PAYLOAD


class TestS3ArchiveGetOfAnInvalidBucketName:
    @pytest.mark.parametrize("uri", BUCKET_NAME_URIS_BOTOCORE_REJECTS)
    def test_reports_not_found_instead_of_leaking_the_parameter_validation_error(
        self, s3_client: S3Client, uri: str
    ) -> None:
        archive = S3Archive(s3_client, ARCHIVE_LOCATION)

        with pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(uri)

        assert raised.value.uri == uri
        assert isinstance(raised.value.__cause__, ParamValidationError)


class TestS3ArchiveOfABucketThatDoesNotExist:
    def test_put_reports_the_archive_unavailable_carrying_the_uri_it_would_have_written(
        self, s3_client: S3Client
    ) -> None:
        archive = S3Archive(s3_client, MISSING_BUCKET_LOCATION)

        with pytest.raises(ArchiveUnavailable) as raised:
            archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        assert raised.value.uri == MISSING_BUCKET_SNAPSHOT_URI

    def test_get_reports_the_archive_unavailable_carrying_the_uri(
        self, s3_client: S3Client
    ) -> None:
        archive = S3Archive(s3_client, ARCHIVE_LOCATION)

        with pytest.raises(ArchiveUnavailable) as raised:
            archive.get(MISSING_BUCKET_SNAPSHOT_URI)

        assert raised.value.uri == MISSING_BUCKET_SNAPSHOT_URI


class TestS3ArchiveRoundTrips:
    @settings(max_examples=25, deadline=None)
    @given(name=ARCHIVE_NAMES, payload=st.binary(max_size=64))
    def test_get_returns_the_payload_put_under_any_printable_name(
        self, aws_session: boto3.Session, name: str, payload: bytes
    ) -> None:
        with moto_s3_client(aws_session) as client:
            archive = S3Archive(client, ARCHIVE_LOCATION)

            uri = archive.put(name, payload)
            fetched = archive.get(uri)

        assert uri == ARCHIVE_LOCATION.uri + name
        assert fetched == payload

    @settings(max_examples=25, deadline=None)
    @given(text=TEXT_WITHOUT_AN_S3_SCHEME)
    def test_get_never_calls_s3_for_text_that_is_not_an_s3_uri(
        self, aws_session: boto3.Session, text: str
    ) -> None:
        client = aws_session.client("s3")
        archive = S3Archive(client, ARCHIVE_LOCATION)

        with Stubber(client), pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(text)

        assert raised.value.uri == text


class TestS3ArchivePutRequests:
    @pytest.mark.parametrize("root", ARCHIVE_ROOTS)
    def test_puts_the_payload_to_the_root_bucket_and_key_for_the_name(
        self, stubbed_s3: StubbedS3, root: S3Location
    ) -> None:
        stubbed_s3.stubber.add_response(
            "put_object",
            {},
            {
                "Bucket": root.bucket,
                "Key": root.prefix + SNAPSHOT_NAME,
                "Body": FIRST_PAYLOAD,
            },
        )
        archive = S3Archive(stubbed_s3.client, root)

        uri = archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        assert uri == f"s3://{root.bucket}/{root.prefix}{SNAPSHOT_NAME}"

    def test_puts_a_name_with_reserved_characters_without_encoding_it(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_response(
            "put_object",
            {},
            {
                "Bucket": LAKE_BUCKET,
                "Key": URI_DELIMITER_KEY,
                "Body": FIRST_PAYLOAD,
            },
        )
        archive = S3Archive(stubbed_s3.client, ARCHIVE_LOCATION)

        uri = archive.put(URI_DELIMITER_NAME, FIRST_PAYLOAD)

        assert uri == URI_DELIMITER_URI

    def test_propagates_client_errors_of_the_put_unchanged(
        self, stubbed_s3: StubbedS3
    ) -> None:
        stubbed_s3.stubber.add_client_error(
            "put_object", service_error_code="AccessDenied", http_status_code=403
        )
        archive = S3Archive(stubbed_s3.client, ARCHIVE_LOCATION)

        with pytest.raises(ClientError) as raised:
            archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        assert raised.value.response["Error"]["Code"] == "AccessDenied"


class TestS3ArchiveGetRequests:
    @pytest.mark.parametrize(
        ("uri", "bucket", "key"),
        [
            pytest.param(SNAPSHOT_URI, LAKE_BUCKET, SNAPSHOT_KEY, id="under-the-root"),
            pytest.param(
                EARLIER_URI, ARCHIVE_BUCKET, EARLIER_KEY, id="outside-the-root"
            ),
            pytest.param(
                RESERVED_URI, LAKE_BUCKET, RESERVED_KEY, id="reserved-characters"
            ),
            pytest.param(
                URI_DELIMITER_URI, LAKE_BUCKET, URI_DELIMITER_KEY, id="uri-delimiters"
            ),
        ],
    )
    def test_gets_the_object_of_the_uri_bucket_and_verbatim_key(
        self, stubbed_s3: StubbedS3, uri: str, bucket: str, key: str
    ) -> None:
        stubbed_s3.stubber.add_response(
            "get_object",
            {"Body": object_body(SECOND_PAYLOAD)},
            {"Bucket": bucket, "Key": key},
        )
        archive = S3Archive(stubbed_s3.client, ARCHIVE_LOCATION)

        payload = archive.get(uri)

        assert payload == SECOND_PAYLOAD

    @pytest.mark.parametrize(
        ("error_code", "http_status"),
        [
            pytest.param("NoSuchKey", 404, id="no-such-key"),
            pytest.param("404", 404, id="bare-404"),
        ],
    )
    def test_reports_not_found_carrying_the_uri_when_the_object_is_missing(
        self, stubbed_s3: StubbedS3, error_code: str, http_status: int
    ) -> None:
        stubbed_s3.stubber.add_client_error(
            "get_object", service_error_code=error_code, http_status_code=http_status
        )
        archive = S3Archive(stubbed_s3.client, ARCHIVE_LOCATION)

        with pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(SNAPSHOT_URI)

        assert raised.value.uri == SNAPSHOT_URI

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
        archive = S3Archive(stubbed_s3.client, ARCHIVE_LOCATION)

        with pytest.raises(ClientError) as raised:
            archive.get(SNAPSHOT_URI)

        assert raised.value.response["Error"]["Code"] == error_code

    @pytest.mark.parametrize("uri", NOT_AN_S3_OBJECT_URIS)
    def test_reports_not_found_for_a_uri_that_is_not_an_s3_object_without_calling_s3(
        self, stubbed_s3: StubbedS3, uri: str
    ) -> None:
        archive = S3Archive(stubbed_s3.client, ARCHIVE_LOCATION)

        with pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(uri)

        assert raised.value.uri == uri
