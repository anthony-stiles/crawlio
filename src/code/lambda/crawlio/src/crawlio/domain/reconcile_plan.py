from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import IdentityError, TableRef
from crawlio.domain.layout import S3Location


class ReconcilePlanError(ValueError):
    pass


class ReconcileAction(StrEnum):
    REGISTER = "register"
    MARK_EMPTY = "mark_empty"
    REMOVE = "remove"
    REPORT_VIOLATION = "report_violation"


def _read_required(data: Mapping[str, object], key: str) -> object:
    if key not in data:
        raise ReconcilePlanError(f"reconcile item is missing {key!r}")

    return data[key]


def _read_text(data: Mapping[str, object], key: str) -> str:
    value = _read_required(data, key)
    if not isinstance(value, str):
        raise ReconcilePlanError(f"{key!r} must be text, got {value!r}")

    return value


def _read_boolean(data: Mapping[str, object], key: str) -> bool:
    value = _read_required(data, key)
    if not isinstance(value, bool):
        raise ReconcilePlanError(f"{key!r} must be true or false, got {value!r}")

    return value


def _read_text_list(data: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = _read_required(data, key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ReconcilePlanError(f"{key!r} must be a list of text, got {value!r}")

    return tuple(value)


def _read_action(data: Mapping[str, object], key: str) -> ReconcileAction:
    text = _read_text(data, key)
    try:
        return ReconcileAction(text)
    except ValueError as error:
        raise ReconcilePlanError(
            f"{key!r} is not a reconcile action: {text!r}"
        ) from error


def _read_table(data: Mapping[str, object]) -> TableRef:
    database = _read_text(data, "database")
    name = _read_text(data, "table")
    try:
        return TableRef(database, name)
    except IdentityError as error:
        raise ReconcilePlanError(str(error)) from error


def _read_location(data: Mapping[str, object], key: str) -> S3Location:
    uri = _read_text(data, key)
    try:
        return S3Location.parse(uri)
    except ValueError as error:
        raise ReconcilePlanError(f"{key!r} is not an s3 uri: {uri!r}") from error


@dataclass(frozen=True, slots=True)
class ReconcileItem:
    table: TableRef
    values: PartitionValues
    action: ReconcileAction
    location: S3Location
    apply: bool

    def __post_init__(self) -> None:
        self._require_no_values_for_a_violation()
        self._require_values_for_a_partition_action()
        self._require_values_that_can_name_a_partition()

    def _require_values_that_can_name_a_partition(self) -> None:
        unusable = [value for value in self.values if not value.strip() or "/" in value]
        if unusable:
            raise ReconcilePlanError(
                f"partition values must not be blank or contain '/', got {unusable!r}"
            )

    def _require_no_values_for_a_violation(self) -> None:
        if self.action is not ReconcileAction.REPORT_VIOLATION:
            return
        if self.values:
            raise ReconcilePlanError(
                f"a reported violation names no partition, got values {self.values!r}"
            )

    def _require_values_for_a_partition_action(self) -> None:
        if self.action is ReconcileAction.REPORT_VIOLATION:
            return
        if not self.values:
            raise ReconcilePlanError(
                f"action {self.action.value!r} needs partition values"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "database": self.table.database,
            "table": self.table.name,
            "values": list(self.values),
            "action": self.action.value,
            "location": self.location.uri,
            "apply": self.apply,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ReconcileItem:
        return cls(
            table=_read_table(data),
            values=_read_text_list(data, "values"),
            action=_read_action(data, "action"),
            location=_read_location(data, "location"),
            apply=_read_boolean(data, "apply"),
        )
