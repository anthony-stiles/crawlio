from collections.abc import Callable

import pyarrow as pa
import pyarrow.parquet as pq

from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    DecimalType,
    HiveType,
    HiveTypeError,
    HiveTypeParser,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.schema import Column, Schema, SchemaError
from crawlio.formats.inspection import InspectionError, require_hive_representable
from crawlio.formats.parquet import PARQUET_MAGIC, ParquetFooter

type ArrowTypePredicate = Callable[[pa.DataType], bool]


def is_null_backed_extension(arrow_type: pa.DataType) -> bool:
    return isinstance(arrow_type, pa.BaseExtensionType) and pa.types.is_null(
        arrow_type.storage_type
    )


FOOTER_LENGTH_BYTES = 4
FOOTER_DECODING_ERRORS = (pa.ArrowException, OSError, UnicodeDecodeError)

LEAF_TYPES: tuple[tuple[ArrowTypePredicate, HiveType], ...] = (
    (pa.types.is_null, NULL_TYPE),
    (is_null_backed_extension, NULL_TYPE),
    (pa.types.is_int8, PrimitiveType("tinyint")),
    (pa.types.is_int16, PrimitiveType("smallint")),
    (pa.types.is_int32, PrimitiveType("int")),
    (pa.types.is_int64, PrimitiveType("bigint")),
    (pa.types.is_uint8, PrimitiveType("smallint")),
    (pa.types.is_uint16, PrimitiveType("int")),
    (pa.types.is_uint32, PrimitiveType("bigint")),
    (pa.types.is_uint64, DecimalType(20, 0)),
    (pa.types.is_float16, PrimitiveType("float")),
    (pa.types.is_float32, PrimitiveType("float")),
    (pa.types.is_float64, PrimitiveType("double")),
    (pa.types.is_boolean, PrimitiveType("boolean")),
    (pa.types.is_string, PrimitiveType("string")),
    (pa.types.is_large_string, PrimitiveType("string")),
    (pa.types.is_string_view, PrimitiveType("string")),
    (pa.types.is_binary, PrimitiveType("binary")),
    (pa.types.is_large_binary, PrimitiveType("binary")),
    (pa.types.is_binary_view, PrimitiveType("binary")),
    (pa.types.is_fixed_size_binary, PrimitiveType("binary")),
    (pa.types.is_date32, PrimitiveType("date")),
    (pa.types.is_date64, PrimitiveType("date")),
    (pa.types.is_timestamp, PrimitiveType("timestamp")),
)

LIST_TYPES: tuple[ArrowTypePredicate, ...] = (
    pa.types.is_list,
    pa.types.is_large_list,
    pa.types.is_fixed_size_list,
    pa.types.is_list_view,
    pa.types.is_large_list_view,
)


class ArrowTypeMapper:
    def schema_of(self, arrow_schema: pa.Schema) -> Schema:
        columns = tuple(self._column_of(field) for field in arrow_schema)
        try:
            return Schema(columns)
        except SchemaError as error:
            raise InspectionError(f"unsupported parquet schema: {error}") from error

    def hive_type_of(self, arrow_type: pa.DataType, path: str) -> HiveType:
        return self._hive_type_at(arrow_type, path, nesting=0)

    def _hive_type_at(
        self, arrow_type: pa.DataType, path: str, nesting: int
    ) -> HiveType:
        value_type = self._without_dictionaries(arrow_type)
        leaf_type = self._leaf_type_of(value_type)
        if leaf_type is not None:
            return leaf_type
        if pa.types.is_decimal(value_type):
            return self._decimal_type_of(value_type, path)
        if any(is_list(value_type) for is_list in LIST_TYPES):
            return self._array_type_of(value_type, path, self._deepen(nesting, path))
        if pa.types.is_map(value_type):
            return self._map_type_of(value_type, path, self._deepen(nesting, path))
        if pa.types.is_struct(value_type):
            return self._struct_type_of(value_type, path, self._deepen(nesting, path))
        raise InspectionError(f"unsupported arrow type {value_type} in column {path}")

    def _column_of(self, field: pa.Field) -> Column:
        name = str(field.name)
        hive_type = self.hive_type_of(field.type, name)
        require_hive_representable(name, hive_type)
        try:
            return Column(name, hive_type)
        except SchemaError as error:
            raise InspectionError(f"unsupported column {name!r}: {error}") from error

    @staticmethod
    def _without_dictionaries(arrow_type: pa.DataType) -> pa.DataType:
        while pa.types.is_dictionary(arrow_type):
            arrow_type = arrow_type.value_type

        return arrow_type

    @staticmethod
    def _deepen(nesting: int, path: str) -> int:
        try:
            return HiveTypeParser.deepen(nesting)
        except HiveTypeError as error:
            raise InspectionError(
                f"unsupported nesting in column {path}: {error}"
            ) from error

    @staticmethod
    def _leaf_type_of(arrow_type: pa.DataType) -> HiveType | None:
        return next((hive for matches, hive in LEAF_TYPES if matches(arrow_type)), None)

    @staticmethod
    def _decimal_type_of(arrow_type: pa.DataType, path: str) -> HiveType:
        try:
            return DecimalType(int(arrow_type.precision), int(arrow_type.scale))
        except HiveTypeError as error:
            raise InspectionError(
                f"unsupported {arrow_type} in column {path}: {error}"
            ) from error

    def _array_type_of(
        self, arrow_type: pa.DataType, path: str, nesting: int
    ) -> HiveType:
        return ArrayType(self._hive_type_at(arrow_type.value_type, path, nesting))

    def _map_type_of(
        self, arrow_type: pa.DataType, path: str, nesting: int
    ) -> HiveType:
        return MapType(
            self._hive_type_at(arrow_type.key_type, path, nesting),
            self._hive_type_at(arrow_type.item_type, path, nesting),
        )

    def _struct_type_of(
        self, arrow_type: pa.DataType, path: str, nesting: int
    ) -> HiveType:
        fields = tuple(
            StructField(
                str(field.name),
                self._hive_type_at(field.type, f"{path}.{field.name}", nesting),
            )
            for field in arrow_type
        )
        try:
            return StructType(fields)
        except HiveTypeError as error:
            raise InspectionError(
                f"unsupported struct in column {path}: {error}"
            ) from error


class PyArrowFooterDecoder:
    def __init__(self) -> None:
        self._type_mapper = ArrowTypeMapper()

    def decode(self, footer: bytes) -> ParquetFooter:
        row_count, arrow_schema = self._read_footer(footer)
        self._require_non_negative(row_count)

        return ParquetFooter(self._type_mapper.schema_of(arrow_schema), row_count)

    @staticmethod
    def _require_non_negative(row_count: int) -> None:
        if row_count < 0:
            raise InspectionError(
                f"cannot decode parquet footer: negative row count {row_count}"
            )

    @staticmethod
    def _read_footer(footer: bytes) -> tuple[int, pa.Schema]:
        footer_length = len(footer).to_bytes(FOOTER_LENGTH_BYTES, "little")
        file_bytes = PARQUET_MAGIC + footer + footer_length + PARQUET_MAGIC
        try:
            metadata = pq.read_metadata(pa.BufferReader(file_bytes))

            return int(metadata.num_rows), metadata.schema.to_arrow_schema()
        except FOOTER_DECODING_ERRORS as error:
            raise InspectionError(f"cannot decode parquet footer: {error}") from error
