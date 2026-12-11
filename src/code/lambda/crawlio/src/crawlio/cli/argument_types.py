import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from crawlio.domain.identity import IdentityError, ObjectKey, TableRef
from crawlio.domain.layout import S3_SCHEME, S3Location, S3LocationError


@dataclass(frozen=True, slots=True)
class TypedTable:
    text: str
    ref: TableRef


class _TablePartArgument:
    def _validated(self, text: str) -> TableRef:
        try:
            return TableRef(text, text)
        except IdentityError as error:
            raise argparse.ArgumentTypeError(
                f"must be a name without '.', got {text!r}"
            ) from error


class DatabaseNameArgument(_TablePartArgument):
    def __call__(self, text: str) -> str:
        return self._validated(text).database


class TableNameArgument(_TablePartArgument):
    def __call__(self, text: str) -> str:
        return self._validated(text).name


class S3LocationArgument:
    def __call__(self, text: str) -> S3Location:
        try:
            return S3Location.parse(text)
        except S3LocationError as error:
            raise argparse.ArgumentTypeError(
                f"must be s3://bucket/prefix/, got {text!r}"
            ) from error


class TableArgument:
    def __call__(self, text: str) -> TypedTable:
        try:
            return TypedTable(text, TableRef.parse(text))
        except IdentityError as error:
            raise argparse.ArgumentTypeError(
                f"must be database.table, got {text!r}"
            ) from error


class InstantArgument:
    def __call__(self, text: str) -> datetime:
        instant = self._parsed(text)
        if instant.utcoffset() is None:
            return instant

        return self._in_utc(instant, text)

    def _parsed(self, text: str) -> datetime:
        try:
            return datetime.fromisoformat(text)
        except ValueError as error:
            raise argparse.ArgumentTypeError(
                f"must be an ISO 8601 instant, got {text!r}"
            ) from error

    def _in_utc(self, instant: datetime, text: str) -> datetime:
        try:
            return instant.astimezone(UTC)
        except OverflowError as error:
            raise argparse.ArgumentTypeError(
                f"must be an instant that UTC can express, got {text!r}"
            ) from error


class ObjectUriArgument:
    def __call__(self, text: str) -> ObjectKey:
        if not text.startswith(S3_SCHEME):
            raise self._malformed(text)
        bucket, _, key = text.removeprefix(S3_SCHEME).partition("/")
        try:
            return ObjectKey(bucket, key)
        except IdentityError as error:
            raise self._malformed(text) from error

    def _malformed(self, text: str) -> argparse.ArgumentTypeError:
        return argparse.ArgumentTypeError(f"must be s3://bucket/key, got {text!r}")


class ConfigLocationArgument:
    def __init__(self) -> None:
        self._object_uri = ObjectUriArgument()

    def __call__(self, text: str) -> ObjectKey | Path:
        if text.startswith(S3_SCHEME):
            return self._object_uri(text)

        return Path(text)
