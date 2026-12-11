import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeGuard

from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.layout import S3_SCHEME
from crawlio.handlers.bounded_error import (
    MAXIMUM_MESSAGE_LENGTH,
    BoundedMessageError,
    BoundedText,
)
from crawlio.ports.archive import Archive, ArchivedObjectNotFound

__all__ = [
    "MAXIMUM_RESULT_FILE_BYTES",
    "MapRunResults",
    "MapRunTally",
    "ResultFileTooLarge",
    "RunStatus",
    "RunSummaryError",
]

MAXIMUM_RESULT_FILE_BYTES = 64 * 1024 * 1024
DESTINATION_BUCKET_FIELD = "DestinationBucket"
RESULT_FILES_FIELD = "ResultFiles"
KEY_FIELD = "Key"
SIZE_FIELD = "Size"
OUTPUT_FIELD = "Output"
PAYLOAD_FIELD = "Payload"
OUTCOME_FIELD = "outcome"
UNREADABLE_OUTCOME = "unreadable"
KNOWN_OUTCOMES = frozenset(outcome.value for outcome in RepairOutcome)
URI_SEPARATOR = ": "


class RunSummaryError(BoundedMessageError):
    pass


class ResultFileTooLarge(RunSummaryError):
    pass


def _archived_uri(bucket: str, key: str) -> str:
    return f"{S3_SCHEME}{bucket}/{key}"


def _is_non_negative_integer(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True, slots=True)
class _ResultFileLimit:
    maximum_bytes: int

    def __post_init__(self) -> None:
        if not _is_non_negative_integer(self.maximum_bytes):
            raise RunSummaryError(
                "maximum_file_bytes must be a non-negative integer, "
                f"got {self.maximum_bytes!r}"
            )

    def enforce(self, uri: str, size: int) -> None:
        if size <= self.maximum_bytes:
            return
        reason = self._reason(size)
        uri_room = MAXIMUM_MESSAGE_LENGTH - len(URI_SEPARATOR) - len(reason)
        shortened_uri = BoundedText(uri).shortened_to(uri_room)
        raise ResultFileTooLarge(f"{shortened_uri}{URI_SEPARATOR}{reason}")

    def _reason(self, size: int) -> str:
        return (
            f"size {size} bytes is above the limit of {self.maximum_bytes} bytes, "
            "the run is too large to summarize in memory"
        )


class RunStatus(StrEnum):
    SUCCEEDED = "succeeded"
    ITEMS_FAILED = "itemsFailed"
    MAP_FAILED = "mapFailed"


class _ResultStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    PENDING = "PENDING"


@dataclass(frozen=True, slots=True)
class MapRunTally:
    succeeded: int
    failed: int
    outcomes: Mapping[str, int]


class _ArchivedJson:
    def __init__(
        self, archive: Archive, bucket: str, key: str, limit: _ResultFileLimit
    ) -> None:
        self._archive = archive
        self._uri = _archived_uri(bucket, key)
        self._limit = limit

    def mapping(self) -> Mapping[str, object]:
        document = self._parsed()
        if not isinstance(document, Mapping):
            raise self.error(f"must be a JSON object, got {type(document).__name__}")

        return document

    def entries(self) -> list[Mapping[str, object]]:
        document = self._parsed()
        if not isinstance(document, list):
            raise self.error(f"must be a JSON array, got {type(document).__name__}")

        return [self._entry(index, element) for index, element in enumerate(document)]

    def error(self, reason: str) -> RunSummaryError:
        return RunSummaryError(f"{self._uri}: {reason}")

    def _entry(self, index: int, element: object) -> Mapping[str, object]:
        if not isinstance(element, Mapping):
            raise self.error(
                f"entry {index} must be a JSON object, got {type(element).__name__}"
            )

        return element

    def _parsed(self) -> object:
        text = self._text()
        try:
            parsed: object = json.loads(text)
        except (ValueError, RecursionError) as error:
            raise self.error(f"must be valid JSON: {error}") from error

        return parsed

    def _text(self) -> str:
        payload = self._payload()
        self._limit.enforce(self._uri, len(payload))
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as error:
            raise self.error(f"must be UTF-8: {error}") from error

    def _payload(self) -> bytes:
        try:
            return self._archive.get(self._uri)
        except ArchivedObjectNotFound as error:
            raise self.error("is not archived") from error


@dataclass(frozen=True, slots=True)
class _Manifest:
    bucket: str
    succeeded: tuple[str, ...]
    failed: tuple[str, ...]
    pending: tuple[str, ...]

    @property
    def not_applied(self) -> tuple[str, ...]:
        return self.failed + self.pending


class _ManifestReader:
    def __init__(self, file: _ArchivedJson, limit: _ResultFileLimit) -> None:
        self._file = file
        self._limit = limit

    def read(self) -> _Manifest:
        document = self._file.mapping()
        result_files = self._result_files(document)
        bucket = self._bucket(document)

        return _Manifest(
            bucket=bucket,
            succeeded=self._keys(bucket, result_files, _ResultStatus.SUCCEEDED),
            failed=self._keys(bucket, result_files, _ResultStatus.FAILED),
            pending=self._keys(bucket, result_files, _ResultStatus.PENDING),
        )

    def _bucket(self, document: Mapping[str, object]) -> str:
        bucket = document.get(DESTINATION_BUCKET_FIELD)
        if not isinstance(bucket, str) or not bucket.strip():
            raise self._file.error(
                f"{DESTINATION_BUCKET_FIELD} must be a non-blank string, got {bucket!r}"
            )

        return bucket

    def _result_files(self, document: Mapping[str, object]) -> Mapping[str, object]:
        result_files = document.get(RESULT_FILES_FIELD)
        if not isinstance(result_files, Mapping):
            raise self._file.error(
                f"{RESULT_FILES_FIELD} must be a JSON object, got {result_files!r}"
            )

        return result_files

    def _keys(
        self, bucket: str, result_files: Mapping[str, object], status: _ResultStatus
    ) -> tuple[str, ...]:
        listings = result_files.get(status, [])
        if not isinstance(listings, list):
            raise self._file.error(
                f"{RESULT_FILES_FIELD}.{status} must be a JSON array, got {listings!r}"
            )

        return tuple(self._key_of(bucket, listing) for listing in listings)

    def _key_of(self, bucket: str, listing: object) -> str:
        fields: Mapping[str, object] = listing if isinstance(listing, Mapping) else {}
        key = fields.get(KEY_FIELD)
        if not isinstance(key, str) or not key.strip():
            raise self._file.error(
                f"a result file listing needs a non-blank string {KEY_FIELD}, "
                f"got {listing!r}"
            )
        self._enforce_listed_size(_archived_uri(bucket, key), fields)

        return key

    def _enforce_listed_size(self, uri: str, fields: Mapping[str, object]) -> None:
        if SIZE_FIELD not in fields:
            return
        size = fields[SIZE_FIELD]
        if not _is_non_negative_integer(size):
            raise self._file.error(
                f"{SIZE_FIELD} must be a non-negative integer, got {size!r}"
            )
        self._limit.enforce(uri, size)


@dataclass(frozen=True, slots=True)
class _ExecutionEntry:
    fields: Mapping[str, object]

    @property
    def outcome(self) -> str:
        outcome = self._apply_response().get(OUTCOME_FIELD)
        if isinstance(outcome, str) and outcome in KNOWN_OUTCOMES:
            return outcome

        return UNREADABLE_OUTCOME

    def _apply_response(self) -> Mapping[str, object]:
        output = self._output()
        payload = output.get(PAYLOAD_FIELD)

        return payload if isinstance(payload, Mapping) else output

    def _output(self) -> Mapping[str, object]:
        output = self.fields.get(OUTPUT_FIELD)
        if isinstance(output, str):
            output = self._parsed(output)

        return output if isinstance(output, Mapping) else {}

    @staticmethod
    def _parsed(text: str) -> object:
        try:
            parsed: object = json.loads(text)
        except ValueError, RecursionError:
            return None

        return parsed


class MapRunResults:
    def __init__(
        self, archive: Archive, maximum_file_bytes: int = MAXIMUM_RESULT_FILE_BYTES
    ) -> None:
        self._archive = archive
        self._limit = _ResultFileLimit(maximum_file_bytes)

    def tally(self, bucket: str, manifest_key: str) -> MapRunTally:
        manifest = _ManifestReader(self._file(bucket, manifest_key), self._limit)
        listed = manifest.read()
        outcomes = Counter(
            _ExecutionEntry(entry).outcome
            for key in listed.succeeded
            for entry in self._entries(listed.bucket, key)
        )

        return MapRunTally(
            succeeded=outcomes.total(),
            failed=self._count(listed.bucket, listed.not_applied),
            outcomes=dict(sorted(outcomes.items())),
        )

    def _count(self, bucket: str, keys: tuple[str, ...]) -> int:
        return sum(len(self._entries(bucket, key)) for key in keys)

    def _entries(self, bucket: str, key: str) -> list[Mapping[str, object]]:
        return self._file(bucket, key).entries()

    def _file(self, bucket: str, key: str) -> _ArchivedJson:
        return _ArchivedJson(self._archive, bucket, key, self._limit)
