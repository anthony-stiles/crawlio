from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Literal, TypedDict

from botocore.exceptions import ClientError

from crawlio.domain.identity import (
    ChecksumType,
    IdentityError,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
)
from crawlio.domain.layout import S3Location
from crawlio.ports.byte_source import InvalidByteRange, ObjectGenerationChanged

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import (
        GetObjectOutputTypeDef,
        HeadObjectOutputTypeDef,
    )

_PREFIX_DELIMITER = "/"
_COMPOSITE_PART_SEPARATOR = "-"
_GENERATION_CHANGE_ERROR_CODES = frozenset(
    {"PreconditionFailed", "NoSuchKey", "NoSuchVersion", "InvalidArgument", "400"}
)
_GENERATION_CHANGE_HTTP_STATUSES = frozenset({412, 404})


class _VersionPin(TypedDict, total=False):
    VersionId: str
    IfMatch: str


def _pin_of(version: ObjectVersion) -> _VersionPin:
    if version.version_id is not None:
        return {"VersionId": version.version_id}

    return {"IfMatch": f'"{version.etag}"'}


class _ChecksumMode(TypedDict, total=False):
    ChecksumMode: Literal["ENABLED"]


def _checksum_mode_of(with_checksum: bool) -> _ChecksumMode:
    return {"ChecksumMode": "ENABLED"} if with_checksum else {}


def _is_generation_change(error: ClientError) -> bool:
    error_code = error.response["Error"].get("Code")
    http_status = error.response["ResponseMetadata"].get("HTTPStatusCode")

    return (
        error_code in _GENERATION_CHANGE_ERROR_CODES
        or http_status in _GENERATION_CHANGE_HTTP_STATUSES
    )


@contextmanager
def _generation_changes_of(version: ObjectVersion) -> Iterator[None]:
    try:
        yield
    except ClientError as error:
        if _is_generation_change(error):
            raise ObjectGenerationChanged(
                version.key.key, version.generation
            ) from error
        raise


def _checksum_type_of(sha256: str, stored_type: str | None) -> ChecksumType:
    if stored_type is not None:
        return ChecksumType(stored_type)
    if _COMPOSITE_PART_SEPARATOR in sha256:
        return ChecksumType.COMPOSITE

    return ChecksumType.FULL_OBJECT


def _checksum_of(response: HeadObjectOutputTypeDef) -> ObjectChecksum | None:
    sha256 = response.get("ChecksumSHA256")
    if sha256 is None:
        return None

    try:
        return ObjectChecksum(
            sha256, _checksum_type_of(sha256, response.get("ChecksumType"))
        )
    except IdentityError:
        return None


def _whole_second_utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None

    return moment.astimezone(UTC).replace(microsecond=0)


class S3ByteSource:
    def __init__(self, client: S3Client, version: ObjectVersion) -> None:
        self._client = client
        self._version = version
        self._last_modified: datetime | None = None
        self._is_last_modified_latched = False
        self._last_modified_lock = Lock()

    @property
    def key(self) -> str:
        return self._version.key.key

    @property
    def size(self) -> int:
        return self._version.size

    @property
    def etag(self) -> str:
        return self._version.etag

    @property
    def last_modified(self) -> datetime | None:
        return self._last_modified

    def read_range(self, offset: int, length: int) -> bytes:
        self._require_range_within_object(offset, length)

        return self._get_pinned_bytes(offset, length)

    def _require_range_within_object(self, offset: int, length: int) -> None:
        if offset < 0 or length < 1 or offset + length > self.size:
            raise InvalidByteRange(
                f"cannot read {length} bytes at offset {offset} "
                f"of {self.size} byte object {self.key}"
            )

    def _get_pinned_bytes(self, offset: int, length: int) -> bytes:
        with _generation_changes_of(self._version):
            response = self._client.get_object(
                Bucket=self._version.key.bucket,
                Key=self.key,
                Range=f"bytes={offset}-{offset + length - 1}",
                **_pin_of(self._version),
            )

        content = response["Body"].read()
        self._latch_last_modified(response)

        return content

    def _latch_last_modified(self, response: GetObjectOutputTypeDef) -> None:
        with self._last_modified_lock:
            if self._is_last_modified_latched:
                return

            self._last_modified = _whole_second_utc(response.get("LastModified"))
            self._is_last_modified_latched = True


class S3ObjectStore:
    def __init__(self, client: S3Client) -> None:
        self._client = client

    def open(self, version: ObjectVersion) -> S3ByteSource:
        return S3ByteSource(self._client, version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        with _generation_changes_of(version):
            response = self._client.head_object(
                Bucket=version.key.bucket,
                Key=version.key.key,
                **_pin_of(version),
                **_checksum_mode_of(with_checksum),
            )

        return ObjectVersion(
            key=version.key,
            size=response["ContentLength"],
            etag=response["ETag"],
            sequencer=version.sequencer,
            version_id=response.get("VersionId"),
            checksum=_checksum_of(response) if with_checksum else None,
            last_modified=_whole_second_utc(response.get("LastModified")),
        )

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=location.bucket, Prefix=location.prefix
        )
        for page in pages:
            for summary in page.get("Contents", []):
                key = ObjectKey(location.bucket, summary["Key"])

                yield ObjectVersion(
                    key,
                    summary["Size"],
                    summary["ETag"],
                    last_modified=_whole_second_utc(summary.get("LastModified")),
                )

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=location.bucket,
            Prefix=location.prefix,
            Delimiter=_PREFIX_DELIMITER,
        )
        for page in pages:
            for common_prefix in page.get("CommonPrefixes", []):
                yield S3Location(location.bucket, common_prefix["Prefix"])
