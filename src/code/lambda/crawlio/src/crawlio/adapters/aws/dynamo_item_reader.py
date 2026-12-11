from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal

from crawlio.adapters.aws.dynamo_items import (
    epoch_seconds,
    moment_of_epoch_seconds,
    parse_timestamp,
    stored_bytes,
)
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
)
from crawlio.domain.state import StateError


class ItemReader:
    def __init__(self, values: Mapping[str, object]) -> None:
        self._values = values

    def text(self, name: str) -> str:
        return self._text_of(self._values.get(name), name)

    def optional_text(self, name: str) -> str | None:
        return self.text(name) if name in self._values else None

    def texts(self, name: str) -> tuple[str, ...]:
        return tuple(self._text_of(value, name) for value in self._list(name))

    def integer(self, name: str) -> int:
        value = self._values.get(name)
        if not isinstance(value, Decimal):
            raise self._unreadable(name, "a number")
        if value != value.to_integral_value():
            raise self._unreadable(name, "a whole number")

        return int(value)

    def optional_integer(self, name: str) -> int | None:
        return self.integer(name) if name in self._values else None

    def flag(self, name: str) -> bool:
        value = self._values.get(name)
        if not isinstance(value, bool):
            raise self._unreadable(name, "a boolean")

        return value

    def counts(self, name: str) -> dict[str, int]:
        nested = self.entry(name)

        return {key: nested.integer(key) for key in nested._values}

    def moment(self, name: str) -> datetime:
        return parse_timestamp(self.text(name))

    def optional_moment(self, name: str) -> datetime | None:
        return self.moment(name) if name in self._values else None

    def epoch_moment(self, name: str) -> datetime:
        value = self._values.get(name)
        if not isinstance(value, Decimal) or not value.is_finite():
            raise self._unreadable(name, "a number")
        try:
            return moment_of_epoch_seconds(value)
        except ValueError as error:
            raise StateError(
                f"attribute {name!r} is not an epoch time: {error}"
            ) from error

    def optional_epoch_moment(self, name: str) -> datetime | None:
        return self.epoch_moment(name) if name in self._values else None

    def optional_bytes(self, name: str) -> bytes | None:
        if name not in self._values:
            return None
        data = stored_bytes(self._values[name])
        if data is None:
            raise self._unreadable(name, "binary")

        return data

    def entry(self, name: str) -> ItemReader:
        return self._nested(self._values.get(name), name)

    def optional_entry(self, name: str) -> ItemReader | None:
        return self.entry(name) if name in self._values else None

    def entries(self, name: str) -> list[ItemReader]:
        return [self._nested(value, name) for value in self._list(name)]

    def _nested(self, value: object, name: str) -> ItemReader:
        if not isinstance(value, Mapping):
            raise self._unreadable(name, "a map")

        return ItemReader(value)

    def _list(self, name: str) -> list[object]:
        value = self._values.get(name)
        if not isinstance(value, list):
            raise self._unreadable(name, "a list")

        return value

    def _text_of(self, value: object, name: str) -> str:
        if not isinstance(value, str):
            raise self._unreadable(name, "text")

        return value

    @staticmethod
    def _unreadable(name: str, expected: str) -> StateError:
        return StateError(f"attribute {name!r} is missing or not {expected}")


def item_error(item: Mapping[str, object], error: Exception) -> StateError:
    return StateError(f"pk={item.get('pk')} sk={item.get('sk')}: {error}")


def decode_item[Decoded](
    item: Mapping[str, object], decoder: Callable[[ItemReader], Decoded]
) -> Decoded:
    try:
        return decoder(ItemReader(item))
    except ValueError as error:
        raise item_error(item, error) from error


def _decode_checksum(reader: ItemReader) -> ObjectChecksum | None:
    sha256 = reader.optional_text("checksumSha256")
    if sha256 is None:
        return None

    return ObjectChecksum(sha256, ChecksumType(reader.text("checksumType")))


def encode_object(version: ObjectVersion) -> dict[str, str | int | Decimal]:
    encoded: dict[str, str | int | Decimal] = {
        "bucket": version.key.bucket,
        "key": version.key.key,
        "size": version.size,
        "etag": version.etag,
    }
    if version.sequencer is not None:
        encoded["sequencer"] = version.sequencer
    if version.version_id is not None:
        encoded["versionId"] = version.version_id
    if version.checksum is not None:
        encoded["checksumSha256"] = version.checksum.sha256
        encoded["checksumType"] = version.checksum.checksum_type.value
    if version.last_modified is not None:
        encoded["lastModified"] = epoch_seconds(version.last_modified)

    return encoded


def decode_object_version(reader: ItemReader) -> ObjectVersion:
    return ObjectVersion(
        ObjectKey(reader.text("bucket"), reader.text("key")),
        reader.integer("size"),
        reader.text("etag"),
        reader.optional_text("sequencer"),
        reader.optional_text("versionId"),
        _decode_checksum(reader),
        reader.optional_epoch_moment("lastModified"),
    )
