import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import unquote_plus

from crawlio.domain.identity import IdentityError, ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent, ObjectEventError, ObjectEventKind

BODY_PATH = "body"
S3_EVENT_SOURCE = "aws:s3"
S3_TEST_EVENT = "s3:TestEvent"
SNS_NOTIFICATION_TYPE = "Notification"
EVENTBRIDGE_S3_SOURCE = "aws.s3"
LIFECYCLE_EXPIRATION_REASON = "Lifecycle Expiration"

S3_EVENT_NAME_PREFIX_KINDS: Mapping[str, ObjectEventKind] = {
    "ObjectCreated:": ObjectEventKind.CREATED,
    "ObjectRemoved:": ObjectEventKind.REMOVED,
    "LifecycleExpiration:": ObjectEventKind.LIFECYCLE_EXPIRED,
}
EVENTBRIDGE_DETAIL_TYPE_KINDS: Mapping[str, ObjectEventKind] = {
    "Object Created": ObjectEventKind.CREATED,
    "Object Deleted": ObjectEventKind.REMOVED,
}


class NotificationDecodeError(ValueError):
    pass


def _utc_moment(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    if moment.utcoffset() is None:
        raise ValueError("time has no UTC offset")

    return moment.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class _JsonObject:
    fields: Mapping[str, object]
    path: str

    @classmethod
    def parse(cls, text: str, path: str) -> _JsonObject:
        try:
            parsed: object = json.loads(text)
        except ValueError as error:
            raise NotificationDecodeError(f"{path} is not valid JSON") from error
        except RecursionError as error:
            raise NotificationDecodeError(f"{path} is nested too deeply") from error

        return cls.of(parsed, path)

    @classmethod
    def of(cls, value: object, path: str) -> _JsonObject:
        if not isinstance(value, dict):
            raise NotificationDecodeError(f"{path} must be a JSON object")

        return cls(value, path)

    def has(self, *names: str) -> bool:
        return all(name in self.fields for name in names)

    def text(self, name: str) -> str:
        value = self._value(name)
        if not isinstance(value, str):
            raise NotificationDecodeError(f"{self._path_of(name)} must be text")

        return value

    def utf8_text(self, name: str) -> str:
        return self._require_utf8(self.text(name), name)

    def percent_decoded_utf8_text(self, name: str) -> str:
        try:
            decoded = unquote_plus(self.text(name), errors="strict")
        except UnicodeDecodeError as error:
            raise NotificationDecodeError(
                f"{self._path_of(name)} is not valid percent-encoded UTF-8"
            ) from error

        return self._require_utf8(decoded, name)

    def expect_text(self, name: str, expected: str) -> None:
        if self.text(name) != expected:
            raise NotificationDecodeError(f"{self._path_of(name)} must be {expected!r}")

    def optional_text(self, name: str) -> str | None:
        return self.text(name) if self.has(name) else None

    def optional_nullable_text(self, name: str) -> str | None:
        return None if self.fields.get(name) is None else self.text(name)

    def optional_non_blank_text(self, name: str) -> str | None:
        text = self.optional_nullable_text(name)
        if text is not None and not text.strip():
            raise NotificationDecodeError(f"{self._path_of(name)} must not be blank")

        return text

    def integer(self, name: str) -> int:
        value = self._value(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise NotificationDecodeError(f"{self._path_of(name)} must be an integer")

        return value

    def timestamp(self, name: str) -> datetime:
        text = self.text(name)
        try:
            return _utc_moment(text)
        except (ValueError, OverflowError) as error:
            raise NotificationDecodeError(
                f"{self._path_of(name)} must be an ISO 8601 time with a UTC offset"
            ) from error

    def section(self, name: str) -> _JsonObject:
        return _JsonObject.of(self._value(name), self._path_of(name))

    def parsed_text(self, name: str) -> _JsonObject:
        return _JsonObject.parse(self.text(name), self._path_of(name))

    def items(self, name: str) -> tuple[_JsonObject, ...]:
        value = self._value(name)
        if not isinstance(value, list):
            raise NotificationDecodeError(f"{self._path_of(name)} must be a list")

        return tuple(
            _JsonObject.of(item, f"{self._path_of(name)}[{index}]")
            for index, item in enumerate(value)
        )

    def _value(self, name: str) -> object:
        if name not in self.fields:
            raise NotificationDecodeError(f"{self._path_of(name)} is missing")

        return self.fields[name]

    def _require_utf8(self, text: str, name: str) -> str:
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as error:
            raise NotificationDecodeError(
                f"{self._path_of(name)} contains a lone surrogate"
            ) from error

        return text

    def _path_of(self, name: str) -> str:
        return f"{self.path}.{name}"


class S3NotificationDecoder:
    def decode(self, body: str, correlation_id: str) -> tuple[ObjectEvent, ...]:
        try:
            document = _JsonObject.parse(body, BODY_PATH)

            return self._decode_document(document, correlation_id)
        except (IdentityError, ObjectEventError) as error:
            raise NotificationDecodeError(
                f"notification describes an invalid object event: {error}"
            ) from error

    def _decode_document(
        self, document: _JsonObject, correlation_id: str
    ) -> tuple[ObjectEvent, ...]:
        if document.has("Event"):
            return self._decode_test_event(document)
        if document.has("Type"):
            return self._decode_sns_envelope(document, correlation_id)
        if document.has("Records"):
            return self._decode_direct_records(document, correlation_id)
        if document.has("source"):
            return self._decode_eventbridge_event(document, correlation_id)
        raise NotificationDecodeError(
            f"{document.path} is not a supported S3 notification"
        )

    def _decode_test_event(self, document: _JsonObject) -> tuple[ObjectEvent, ...]:
        if document.text("Event") != S3_TEST_EVENT:
            raise NotificationDecodeError(
                f"{document.path}.Event is not {S3_TEST_EVENT!r}"
            )

        return ()

    def _decode_sns_envelope(
        self, envelope: _JsonObject, correlation_id: str
    ) -> tuple[ObjectEvent, ...]:
        envelope.expect_text("Type", SNS_NOTIFICATION_TYPE)

        return self._decode_document(envelope.parsed_text("Message"), correlation_id)

    def _decode_direct_records(
        self, document: _JsonObject, correlation_id: str
    ) -> tuple[ObjectEvent, ...]:
        events = (
            self._decode_record(record, correlation_id)
            for record in document.items("Records")
        )

        return tuple(event for event in events if event is not None)

    def _decode_record(
        self, record: _JsonObject, correlation_id: str
    ) -> ObjectEvent | None:
        record.expect_text("eventSource", S3_EVENT_SOURCE)
        kind = self._kind_of_event_name(record.text("eventName"))
        if kind is None:
            return None
        key, version = self._record_object(record.section("s3"), kind)

        return ObjectEvent(
            kind, key, version, record.timestamp("eventTime"), correlation_id
        )

    def _record_object(
        self, s3: _JsonObject, kind: ObjectEventKind
    ) -> tuple[ObjectKey, ObjectVersion | None]:
        s3_object = s3.section("object")
        key = ObjectKey(
            s3.section("bucket").text("name"),
            s3_object.percent_decoded_utf8_text("key"),
        )

        return key, self._version_of(s3_object, key, "eTag", "versionId", kind)

    def _kind_of_event_name(self, event_name: str) -> ObjectEventKind | None:
        for prefix, kind in S3_EVENT_NAME_PREFIX_KINDS.items():
            if event_name.startswith(prefix):
                return kind

        return None

    def _decode_eventbridge_event(
        self, event: _JsonObject, correlation_id: str
    ) -> tuple[ObjectEvent, ...]:
        event.expect_text("source", EVENTBRIDGE_S3_SOURCE)
        kind = EVENTBRIDGE_DETAIL_TYPE_KINDS.get(event.text("detail-type"))
        if kind is None:
            return ()
        detail = event.section("detail")
        kind = self._kind_with_expiration(kind, detail)
        key, version = self._detail_object(detail, kind)

        return (
            ObjectEvent(kind, key, version, event.timestamp("time"), correlation_id),
        )

    def _kind_with_expiration(
        self, kind: ObjectEventKind, detail: _JsonObject
    ) -> ObjectEventKind:
        if kind is ObjectEventKind.REMOVED and self._is_lifecycle_expiration(detail):
            return ObjectEventKind.LIFECYCLE_EXPIRED

        return kind

    def _is_lifecycle_expiration(self, detail: _JsonObject) -> bool:
        return detail.optional_text("reason") == LIFECYCLE_EXPIRATION_REASON

    def _detail_object(
        self, detail: _JsonObject, kind: ObjectEventKind
    ) -> tuple[ObjectKey, ObjectVersion | None]:
        detail_object = detail.section("object")
        key = ObjectKey(
            detail.section("bucket").text("name"), detail_object.utf8_text("key")
        )

        return key, self._version_of(detail_object, key, "etag", "version-id", kind)

    def _version_of(
        self,
        s3_object: _JsonObject,
        key: ObjectKey,
        etag_name: str,
        version_id_name: str,
        kind: ObjectEventKind,
    ) -> ObjectVersion | None:
        is_required = kind is ObjectEventKind.CREATED
        if not is_required and not s3_object.has("size", etag_name):
            return None

        return ObjectVersion(
            key,
            s3_object.integer("size"),
            s3_object.text(etag_name),
            s3_object.optional_text("sequencer") or None,
            s3_object.optional_non_blank_text(version_id_name),
        )
