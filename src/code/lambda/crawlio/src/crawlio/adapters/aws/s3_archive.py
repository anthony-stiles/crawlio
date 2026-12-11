from typing import TYPE_CHECKING

from botocore.exceptions import ClientError, ParamValidationError

from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.ports.archive import ArchivedObjectNotFound, ArchiveUnavailable

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

S3_URI_SCHEME = "s3://"
KEY_DELIMITER = "/"
MISSING_OBJECT_ERROR_CODES = frozenset({"NoSuchKey", "404"})
MISSING_BUCKET_ERROR_CODE = "NoSuchBucket"


def split_object_uri(uri: str) -> tuple[str, str] | None:
    if not uri.startswith(S3_URI_SCHEME):
        return None
    bucket, _, key = uri.removeprefix(S3_URI_SCHEME).partition(KEY_DELIMITER)
    if not bucket or not key:
        return None

    return bucket, key


def is_missing_object(error: ClientError) -> bool:
    return error.response["Error"].get("Code") in MISSING_OBJECT_ERROR_CODES


def is_missing_bucket(error: ClientError) -> bool:
    return error.response["Error"].get("Code") == MISSING_BUCKET_ERROR_CODE


class S3Archive:
    def __init__(self, client: S3Client, root: S3Location) -> None:
        self._client = client
        self._root = root

    def put(self, name: str, payload: bytes) -> str:
        object_key = ObjectKey(self._root.bucket, self._root.key_for(name))
        try:
            self._client.put_object(
                Bucket=object_key.bucket, Key=object_key.key, Body=payload
            )
        except ClientError as error:
            if is_missing_bucket(error):
                raise ArchiveUnavailable(object_key.uri) from error
            raise

        return object_key.uri

    def get(self, uri: str) -> bytes:
        bucket_and_key = split_object_uri(uri)
        if bucket_and_key is None:
            raise ArchivedObjectNotFound(uri)
        bucket, key = bucket_and_key
        try:
            response = self._client.get_object(Bucket=bucket, Key=key)
        except ParamValidationError as error:
            raise ArchivedObjectNotFound(uri) from error
        except ClientError as error:
            if is_missing_object(error):
                raise ArchivedObjectNotFound(uri) from error
            if is_missing_bucket(error):
                raise ArchiveUnavailable(uri) from error
            raise

        return response["Body"].read()
