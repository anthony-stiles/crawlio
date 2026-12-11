import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, cast

from botocore.exceptions import ParamValidationError
from botocore.loaders import create_loader
from botocore.model import ListShape, MapShape, ServiceModel, Shape, StructureShape
from botocore.validate import validate_parameters

from crawlio.domain.catalog import CorruptSnapshot
from crawlio.domain.layout import S3Location, S3LocationError

if TYPE_CHECKING:
    from mypy_boto3_glue.type_defs import TableInputTypeDef

UNSTORED_TABLE_MEMBERS = frozenset(
    {"FederatedTable", "LastAccessTime", "LastAnalyzedTime"}
)
JSON_SEPARATORS = (",", ":")


@cache
def table_input_shape() -> StructureShape:
    model = ServiceModel(
        create_loader().load_service_model("glue", "service-2"), "glue"
    )

    return cast(StructureShape, model.shape_for("TableInput"))


def require_s3_location(table_input: TableInputTypeDef) -> None:
    descriptor = table_input.get("StorageDescriptor")
    location = descriptor.get("Location", "") if descriptor else ""
    try:
        S3Location.parse(location)
    except S3LocationError as error:
        raise CorruptSnapshot(
            f"snapshot has no s3 storage location, found {location!r}"
        ) from error


def kept_value(value: object, shape: Shape) -> object:
    if isinstance(shape, StructureShape) and isinstance(value, dict):
        return kept_members(value, shape)
    if isinstance(shape, ListShape) and isinstance(value, list):
        return [kept_value(item, shape.member) for item in value]
    if isinstance(shape, MapShape) and isinstance(value, dict):
        return {key: kept_value(item, shape.value) for key, item in value.items()}

    return value


def kept_members(
    members: Mapping[str, object], shape: StructureShape
) -> dict[str, object]:
    return {
        name: kept_value(value, shape.members[name])
        for name, value in members.items()
        if name in shape.members
    }


def kept_table_members(table: Mapping[str, object]) -> dict[str, object]:
    stored = {
        name: value
        for name, value in table.items()
        if name not in UNSTORED_TABLE_MEMBERS
    }

    return kept_members(stored, table_input_shape())


@dataclass(frozen=True, slots=True)
class GlueTableSnapshot:
    _text: str

    @classmethod
    def from_table(cls, table: Mapping[str, object]) -> GlueTableSnapshot:
        kept = kept_table_members(table)

        return cls(json.dumps(kept, sort_keys=True, separators=JSON_SEPARATORS))

    @classmethod
    def parse(cls, text: str) -> GlueTableSnapshot:
        try:
            document: object = json.loads(text)
        except json.JSONDecodeError as error:
            raise CorruptSnapshot("snapshot is not valid json") from error
        if not isinstance(document, dict):
            raise CorruptSnapshot("snapshot is not a json object")
        if not isinstance(document.get("StorageDescriptor"), dict):
            raise CorruptSnapshot("snapshot has no storage descriptor")

        return cls.from_table(document)

    @property
    def text(self) -> str:
        return self._text

    def table_input(self) -> TableInputTypeDef:
        return cast("TableInputTypeDef", json.loads(self._text))

    def valid_table_input(self, name: str) -> TableInputTypeDef:
        table_input = self.table_input()
        table_input["Name"] = name
        try:
            validate_parameters(table_input, table_input_shape())
        except ParamValidationError as error:
            raise CorruptSnapshot(f"snapshot is malformed for glue: {error}") from error
        require_s3_location(table_input)

        return table_input
