from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from functools import reduce
from itertools import count

from crawlio.domain.hive_types import (
    ArrayType,
    HiveType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.schema import Column, Schema, SchemaError
from crawlio.formats.inspection import InspectionError, require_hive_representable

SMALLEST_BIGINT = -(2**63)
LARGEST_BIGINT = 2**63 - 1
OPENX_PATH_SEPARATOR = ","


class ScalarKind(StrEnum):
    STRING = "string"
    BOOLEAN = "boolean"
    BIGINT = "bigint"
    DOUBLE = "double"


NUMERIC_KINDS = frozenset({ScalarKind.BIGINT, ScalarKind.DOUBLE})


@dataclass(frozen=True, slots=True)
class JsonObject:
    entries: list[tuple[str, object]]

    def values(self) -> Iterator[object]:
        return (value for _, value in self.entries)


@dataclass(frozen=True, slots=True)
class NullShape:
    pass


@dataclass(frozen=True, slots=True)
class ScalarShape:
    kind: ScalarKind

    def hive_type(self) -> HiveType:
        return PrimitiveType(self.kind.value)

    def merged_with(self, other: ScalarShape) -> ScalarShape:
        if self == other:
            return self
        if self.kind in NUMERIC_KINDS and other.kind in NUMERIC_KINDS:
            return DOUBLE_SHAPE

        return STRING_SHAPE


@dataclass(slots=True)
class ArrayShape:
    element: TypedShape

    def hive_type(self) -> HiveType:
        return ArrayType(self.element.hive_type())

    def absorb(self, other: ArrayShape) -> ArrayShape:
        self.element = merge_typed_shapes(self.element, other.element)

        return self


@dataclass(slots=True)
class FieldShape:
    position: int
    name: str
    shape: TypedShape

    def struct_field(self) -> StructField:
        return StructField(self.name, self.shape.hive_type())

    def absorb(self, other: FieldShape) -> None:
        self.shape = merge_typed_shapes(self.shape, other.shape)
        if other.position < self.position:
            self.position = other.position
            self.name = other.name


@dataclass(slots=True)
class StructShape:
    fields: dict[str, FieldShape] = field(default_factory=dict)

    def struct_fields(self) -> tuple[StructField, ...]:
        in_document_order = sorted(
            self.fields.values(), key=lambda member: member.position
        )

        return tuple(member.struct_field() for member in in_document_order)

    def hive_type(self) -> HiveType:
        return StructType(self.struct_fields())

    def absorb(self, other: StructShape) -> StructShape:
        if len(self.fields) < len(other.fields):
            self.fields, other.fields = other.fields, self.fields
        self.add_all(other.fields.values())

        return self

    def add_all(self, additions: Iterable[FieldShape]) -> None:
        for addition in additions:
            self.add(addition)

    def add(self, addition: FieldShape) -> None:
        key = addition.name.lower()
        existing = self.fields.get(key)
        if existing is None:
            self.fields[key] = addition
            return
        existing.absorb(addition)


type TypedShape = ScalarShape | ArrayShape | StructShape
type Shape = NullShape | TypedShape

NULL_SHAPE: Shape = NullShape()
STRING_SHAPE = ScalarShape(ScalarKind.STRING)
BOOLEAN_SHAPE = ScalarShape(ScalarKind.BOOLEAN)
BIGINT_SHAPE = ScalarShape(ScalarKind.BIGINT)
DOUBLE_SHAPE = ScalarShape(ScalarKind.DOUBLE)


def merge_shapes(first: Shape, second: Shape) -> Shape:
    if isinstance(first, NullShape):
        return second
    if isinstance(second, NullShape):
        return first

    return merge_typed_shapes(first, second)


def merge_typed_shapes(first: TypedShape, second: TypedShape) -> TypedShape:
    if isinstance(first, ScalarShape) and isinstance(second, ScalarShape):
        return first.merged_with(second)
    if isinstance(first, ArrayShape) and isinstance(second, ArrayShape):
        return first.absorb(second)
    if isinstance(first, StructShape) and isinstance(second, StructShape):
        return first.absorb(second)

    return STRING_SHAPE


class ShapeReader:
    def __init__(self) -> None:
        self._positions = count()

    def typed_fields(self, document: JsonObject) -> Iterator[FieldShape]:
        for name, value in document.entries:
            shape = self.shape_of(value)
            if not isinstance(shape, NullShape):
                yield FieldShape(next(self._positions), name, shape)

    def shape_of(self, value: object) -> Shape:
        if value is None:
            return NULL_SHAPE
        if isinstance(value, bool):
            return BOOLEAN_SHAPE
        if isinstance(value, int):
            return (
                BIGINT_SHAPE
                if SMALLEST_BIGINT <= value <= LARGEST_BIGINT
                else DOUBLE_SHAPE
            )
        if isinstance(value, float):
            return DOUBLE_SHAPE
        if isinstance(value, str):
            return STRING_SHAPE
        if isinstance(value, list):
            return self._array_shape_of(value)
        if isinstance(value, JsonObject):
            return self._struct_shape_of(value)

        raise InspectionError(f"unsupported JSON value of type {type(value).__name__}")

    def _array_shape_of(self, elements: list[object]) -> Shape:
        element = reduce(merge_shapes, map(self.shape_of, elements), NULL_SHAPE)
        if isinstance(element, NullShape):
            return NULL_SHAPE

        return ArrayShape(element)

    def _struct_shape_of(self, document: JsonObject) -> Shape:
        struct = StructShape()
        struct.add_all(self.typed_fields(document))
        if not struct.fields:
            return NULL_SHAPE

        return struct


class JsonSchemaInferrer:
    def infer(self, key: str, documents: Iterable[JsonObject]) -> Schema:
        reader = ShapeReader()
        top_level = StructShape()
        for document in documents:
            top_level.add_all(reader.typed_fields(document))
        try:
            return Schema(tuple(map(self._column, top_level.struct_fields())))
        except SchemaError as error:
            raise InspectionError(f"{key} has an invalid column: {error}") from error

    @staticmethod
    def _column(struct_field: StructField) -> Column:
        require_name_without_path_separator(struct_field.name)
        require_hive_representable(struct_field.name, struct_field.type)

        return Column(struct_field.name, struct_field.type)


def require_name_without_path_separator(column_name: str) -> None:
    if OPENX_PATH_SEPARATOR in column_name:
        raise InspectionError(
            f"column {column_name!r} cannot be mapped by the OpenX JSON SerDe: "
            f"names must not contain {OPENX_PATH_SEPARATOR!r}"
        )
