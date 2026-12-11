from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from crawlio.config.document import CrawlioConfig
from crawlio.config.loader import ConfigLoader
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.layout import BucketNameError, S3Location
from crawlio.ports.object_store import ObjectStore

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

TEXT_ENCODING = "utf-8-sig"
UNKNOWN_ERROR_CODE = "Unknown"
MISSING_OBJECT_CODE = "NoSuchKey"
KEY_SEPARATOR = "/"


class ConfigSourceError(ValueError):
    @classmethod
    def unreadable_object(
        cls, location: ObjectKey, reason: object
    ) -> ConfigSourceError:
        return cls(f"cannot read config object {location.uri}: {reason}")


class ConfigObjects(Protocol):
    def read(self, location: ObjectKey) -> bytes: ...


class S3ConfigObjects:
    def __init__(self, s3_client: Callable[[], S3Client]) -> None:
        self._s3_client = s3_client

    def read(self, location: ObjectKey) -> bytes:
        try:
            response = self._s3_client().get_object(
                Bucket=location.bucket, Key=location.key
            )
            return response["Body"].read()
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", UNKNOWN_ERROR_CODE)
            raise ConfigSourceError.unreadable_object(location, code) from error
        except BotoCoreError as error:
            raise ConfigSourceError.unreadable_object(location, error) from error


class StoredConfigObjects:
    def __init__(self, objects: ObjectStore) -> None:
        self._objects = objects

    def read(self, location: ObjectKey) -> bytes:
        source = self._objects.open(self._find(location))
        if source.size == 0:
            return b""

        return source.read_range(0, source.size)

    def _find(self, location: ObjectKey) -> ObjectVersion:
        for version in self._objects.list_objects(self._folder_of(location)):
            if version.key == location:
                return version

        raise ConfigSourceError.unreadable_object(location, MISSING_OBJECT_CODE)

    def _folder_of(self, location: ObjectKey) -> S3Location:
        folder_prefix, separator, _name = location.key.rpartition(KEY_SEPARATOR)
        try:
            return S3Location(location.bucket, folder_prefix + separator)
        except BucketNameError as error:
            raise ConfigSourceError.unreadable_object(location, error) from error


class ConfigSource:
    def __init__(self, objects: ConfigObjects) -> None:
        self._objects = objects

    def read(self, location: ObjectKey | Path) -> str:
        if isinstance(location, ObjectKey):
            return self._decode(self._objects.read(location), location.uri)

        return self._read_file(location)

    def load(self, location: ObjectKey | Path) -> CrawlioConfig:
        return ConfigLoader().parse(self.read(location))

    def _read_file(self, path: Path) -> str:
        try:
            body = path.read_bytes()
        except OSError as error:
            raise ConfigSourceError(
                f"cannot read config file {path}: {error}"
            ) from error

        return self._decode(body, str(path))

    def _decode(self, body: bytes, source: str) -> str:
        try:
            return body.decode(TEXT_ENCODING)
        except UnicodeDecodeError as error:
            raise ConfigSourceError(
                f"config {source} is not valid UTF-8: {error}"
            ) from error
