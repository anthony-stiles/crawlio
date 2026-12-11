import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import NoReturn

from crawlio.domain.reconcile_plan import ReconcileItem, ReconcilePlanError
from crawlio.handlers.bounded_error import BoundedMessageError


class PlanCodecError(BoundedMessageError):
    pass


@dataclass(frozen=True, slots=True)
class PlanFile:
    payload: bytes
    item_count: int


class ReconcilePlanCodec:
    def encode(self, items: Iterable[ReconcileItem]) -> PlanFile:
        entries = [item.to_dict() for item in items]
        payload = json.dumps(entries, separators=(",", ":")).encode("utf-8")

        return PlanFile(payload, len(entries))

    def decode(self, payload: bytes) -> tuple[ReconcileItem, ...]:
        elements = self._parse_array(payload)

        return tuple(
            self._decode_element(index, element)
            for index, element in enumerate(elements)
        )

    def item_from(self, data: Mapping[str, object]) -> ReconcileItem:
        try:
            return ReconcileItem.from_dict(self._require_object(data))
        except ReconcilePlanError as error:
            raise PlanCodecError(str(error)) from error

    def _require_object(self, data: object) -> Mapping[str, object]:
        if not isinstance(data, Mapping):
            raise PlanCodecError(
                f"a reconcile item must be an object, got {type(data).__name__}"
            )

        return data

    def _parse_array(self, payload: bytes) -> list[object]:
        parsed = self._parse_json(self._read_text(payload))
        if not isinstance(parsed, list):
            raise PlanCodecError(
                f"a reconcile plan must be a JSON array, got {type(parsed).__name__}"
            )

        return parsed

    def _read_text(self, payload: bytes) -> str:
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PlanCodecError(f"a reconcile plan must be UTF-8: {error}") from error

    def _parse_json(self, text: str) -> object:
        try:
            parsed: object = json.loads(
                text,
                parse_constant=self._reject_constant,
                object_pairs_hook=self._reject_repeated_keys,
            )
        except (ValueError, RecursionError) as error:
            raise PlanCodecError(
                f"a reconcile plan must be valid JSON: {error}"
            ) from error

        return parsed

    def _reject_constant(self, constant: str) -> NoReturn:
        raise PlanCodecError(f"{constant} is not a JSON value")

    def _reject_repeated_keys(
        self, pairs: list[tuple[str, object]]
    ) -> dict[str, object]:
        members: dict[str, object] = {}
        for key, value in pairs:
            if key in members:
                raise PlanCodecError(f"object repeats the key {key!r}")
            members[key] = value

        return members

    def _decode_element(self, index: int, element: object) -> ReconcileItem:
        try:
            return self.item_from(self._require_object(element))
        except PlanCodecError as error:
            raise PlanCodecError(f"plan element {index}: {error}") from error
