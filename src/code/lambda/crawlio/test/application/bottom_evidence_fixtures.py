import io
from dataclasses import dataclass

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    SchemaChange,
)
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    HiveType,
    MapType,
    NullType,
    PrimitiveType,
    StructType,
)
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column, Schema

from .typed_evidence_fixtures import BIGINT, INT, STRING, schema_of, struct_of

ANCHOR_COLUMN = Column("anchor", STRING)
PLAIN_NULL = pa.null()
NULL_BACKED_EXTENSION = pa.opaque(pa.null(), "example", "probe")
ARROW_PRIMITIVES = {"string": pa.string(), "int": pa.int32(), "bigint": pa.int64()}

NAMED_READERS = tuple(reader for reader in Reader if reader is not Reader.UNKNOWN)
ATHENA = ReaderSet((Reader.ATHENA_V3,))
UNKNOWN = ReaderSet.unknown()
READER_SETS_BY_ID = {
    "unknown": UNKNOWN,
    "athena-v3": ATHENA,
    "spark-3.5": ReaderSet((Reader.SPARK_3_5,)),
    "spark-4": ReaderSet((Reader.SPARK_4,)),
    "hive-3": ReaderSet((Reader.HIVE_3,)),
    "every-named-reader": ReaderSet(NAMED_READERS),
}


def narrower(path: str, catalog_type: HiveType) -> SchemaChange:
    return SchemaChange(ChangeKind.TYPE_NARROWER_IN_FILE, path, catalog_type, NULL_TYPE)


@dataclass(frozen=True, slots=True)
class BottomCase:
    catalog: Schema
    bottoms: Schema
    narrower: tuple[SchemaChange, ...]
    is_writable: bool = True

    @property
    def table(self) -> Schema:
        return Schema((ANCHOR_COLUMN, *self.catalog.columns))

    @property
    def bottoms_with_anchor(self) -> Schema:
        return Schema((ANCHOR_COLUMN, *self.bottoms.columns))


def bottom_case(
    catalog: Schema,
    bottoms: Schema,
    *narrower_changes: SchemaChange,
    is_writable: bool = True,
) -> BottomCase:
    return BottomCase(catalog, bottoms, narrower_changes, is_writable)


TAGS = ArrayType(STRING)
GRID = ArrayType(ArrayType(INT))
LINES = ArrayType(struct_of(sku=STRING))
DETAIL = struct_of(a=STRING, b=INT)
NESTED_DETAIL = struct_of(inner=struct_of(x=STRING), label=INT)
ATTRS = MapType(STRING, INT)
STRUCT_ATTRS = MapType(STRING, struct_of(x=INT))
DEEP = struct_of(items=ArrayType(struct_of(attrs=ATTRS)))
ARRAY_FIELD_DETAIL = struct_of(a=STRING, b=ArrayType(INT))

SCALAR = bottom_case(
    schema_of(id=BIGINT), schema_of(id=NULL_TYPE), narrower("id", BIGINT)
)
SEVERAL_SCALARS = bottom_case(
    schema_of(id=BIGINT, name=STRING),
    schema_of(id=NULL_TYPE, name=NULL_TYPE),
    narrower("id", BIGINT),
    narrower("name", STRING),
)
ARRAY_COLUMN = bottom_case(
    schema_of(tags=TAGS), schema_of(tags=NULL_TYPE), narrower("tags", TAGS)
)
STRUCT_COLUMN = bottom_case(
    schema_of(detail=DETAIL), schema_of(detail=NULL_TYPE), narrower("detail", DETAIL)
)
MAP_COLUMN = bottom_case(
    schema_of(attrs=ATTRS), schema_of(attrs=NULL_TYPE), narrower("attrs", ATTRS)
)
ARRAY_ELEMENT = bottom_case(
    schema_of(tags=TAGS),
    schema_of(tags=ArrayType(NULL_TYPE)),
    narrower("tags.element", STRING),
)
NESTED_ARRAY_ELEMENT = bottom_case(
    schema_of(grid=GRID),
    schema_of(grid=ArrayType(ArrayType(NULL_TYPE))),
    narrower("grid.element.element", INT),
)
ARRAY_OF_ARRAYS_AS_VOID = bottom_case(
    schema_of(grid=GRID),
    schema_of(grid=ArrayType(NULL_TYPE)),
    narrower("grid.element", ArrayType(INT)),
)
STRUCT_ELEMENT = bottom_case(
    schema_of(lines=LINES),
    schema_of(lines=ArrayType(NULL_TYPE)),
    narrower("lines.element", struct_of(sku=STRING)),
)
STRUCT_ELEMENT_FIELD = bottom_case(
    schema_of(lines=LINES),
    schema_of(lines=ArrayType(struct_of(sku=NULL_TYPE))),
    narrower("lines.element.sku", STRING),
)
STRUCT_FIELDS = bottom_case(
    schema_of(detail=DETAIL),
    schema_of(detail=struct_of(a=NULL_TYPE, b=NULL_TYPE)),
    narrower("detail.a", STRING),
    narrower("detail.b", INT),
)
SINGLE_STRUCT_FIELD = bottom_case(
    schema_of(detail=struct_of(a=STRING)),
    schema_of(detail=struct_of(a=NULL_TYPE)),
    narrower("detail.a", STRING),
)
NESTED_STRUCT_LEAVES = bottom_case(
    schema_of(detail=NESTED_DETAIL),
    schema_of(detail=struct_of(inner=struct_of(x=NULL_TYPE), label=NULL_TYPE)),
    narrower("detail.inner.x", STRING),
    narrower("detail.label", INT),
)
NESTED_STRUCT_AS_VOID = bottom_case(
    schema_of(detail=NESTED_DETAIL),
    schema_of(detail=struct_of(inner=NULL_TYPE, label=NULL_TYPE)),
    narrower("detail.inner", struct_of(x=STRING)),
    narrower("detail.label", INT),
)
MAP_VALUE = bottom_case(
    schema_of(attrs=ATTRS),
    schema_of(attrs=MapType(STRING, NULL_TYPE)),
    narrower("attrs.value", INT),
)
MAP_STRUCT_VALUE_FIELD = bottom_case(
    schema_of(attrs=STRUCT_ATTRS),
    schema_of(attrs=MapType(STRING, struct_of(x=NULL_TYPE))),
    narrower("attrs.value.x", INT),
)
MAP_KEY = bottom_case(
    schema_of(attrs=ATTRS),
    schema_of(attrs=MapType(NULL_TYPE, INT)),
    narrower("attrs.key", STRING),
    is_writable=False,
)
MAP_KEY_AND_VALUE = bottom_case(
    schema_of(attrs=ATTRS),
    schema_of(attrs=MapType(NULL_TYPE, NULL_TYPE)),
    narrower("attrs.key", STRING),
    narrower("attrs.value", INT),
    is_writable=False,
)
DEEP_CHAIN = bottom_case(
    schema_of(deep=DEEP),
    schema_of(
        deep=struct_of(items=ArrayType(struct_of(attrs=MapType(STRING, NULL_TYPE))))
    ),
    narrower("deep.items.element.attrs.value", INT),
)
STRUCT_WITH_ARRAY_FIELD = bottom_case(
    schema_of(detail=ARRAY_FIELD_DETAIL),
    schema_of(detail=struct_of(a=NULL_TYPE, b=ArrayType(NULL_TYPE))),
    narrower("detail.a", STRING),
    narrower("detail.b.element", INT),
)
EVERY_POSITION = bottom_case(
    schema_of(
        id=BIGINT,
        tags=TAGS,
        lines=LINES,
        detail=DETAIL,
        attrs=ATTRS,
        deep=DEEP,
    ),
    schema_of(
        id=NULL_TYPE,
        tags=ArrayType(NULL_TYPE),
        lines=ArrayType(struct_of(sku=NULL_TYPE)),
        detail=struct_of(a=NULL_TYPE, b=NULL_TYPE),
        attrs=MapType(STRING, NULL_TYPE),
        deep=struct_of(items=ArrayType(struct_of(attrs=MapType(STRING, NULL_TYPE)))),
    ),
    narrower("id", BIGINT),
    narrower("tags.element", STRING),
    narrower("lines.element.sku", STRING),
    narrower("detail.a", STRING),
    narrower("detail.b", INT),
    narrower("attrs.value", INT),
    narrower("deep.items.element.attrs.value", INT),
)

CASES_BY_ID = {
    "scalar": SCALAR,
    "several-scalars": SEVERAL_SCALARS,
    "array-column": ARRAY_COLUMN,
    "struct-column": STRUCT_COLUMN,
    "map-column": MAP_COLUMN,
    "array-element": ARRAY_ELEMENT,
    "nested-array-element": NESTED_ARRAY_ELEMENT,
    "array-of-arrays-as-void": ARRAY_OF_ARRAYS_AS_VOID,
    "struct-element": STRUCT_ELEMENT,
    "struct-element-field": STRUCT_ELEMENT_FIELD,
    "struct-fields": STRUCT_FIELDS,
    "single-struct-field": SINGLE_STRUCT_FIELD,
    "nested-struct-leaves": NESTED_STRUCT_LEAVES,
    "nested-struct-as-void": NESTED_STRUCT_AS_VOID,
    "map-value": MAP_VALUE,
    "map-struct-value-field": MAP_STRUCT_VALUE_FIELD,
    "map-key": MAP_KEY,
    "map-key-and-value": MAP_KEY_AND_VALUE,
    "deep-chain": DEEP_CHAIN,
    "struct-with-array-field": STRUCT_WITH_ARRAY_FIELD,
    "every-position": EVERY_POSITION,
}
BOTTOM_CASES = [pytest.param(case, id=name) for name, case in CASES_BY_ID.items()]
WRITABLE_BOTTOM_CASES = [
    pytest.param(case, id=name)
    for name, case in CASES_BY_ID.items()
    if case.is_writable
]

PRESET_POLICIES = [
    pytest.param(
        EvolutionPolicy.from_preset(preset, readers=readers), id=f"{preset}-{name}"
    )
    for preset in EvolutionPreset
    for name, readers in READER_SETS_BY_ID.items()
]
OVERRIDE_RECIPES = [
    (
        "narrower-ignored",
        EvolutionPreset.AUTO,
        {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE},
        False,
        ReaderSet.unknown(),
    ),
    (
        "narrower-ignored-athena-v3",
        EvolutionPreset.MANUAL,
        {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE},
        False,
        ATHENA,
    ),
    (
        "narrower-proposed",
        EvolutionPreset.ADDITIVE,
        {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.PROPOSE},
        False,
        ReaderSet.unknown(),
    ),
    (
        "narrower-quarantined",
        EvolutionPreset.AUTO,
        {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.QUARANTINE},
        False,
        ReaderSet.unknown(),
    ),
    (
        "missing-quarantined",
        EvolutionPreset.MANUAL,
        {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE},
        False,
        ReaderSet.unknown(),
    ),
    (
        "missing-proposed",
        EvolutionPreset.ADDITIVE,
        {
            ChangeKind.COLUMN_MISSING: EvolutionAction.PROPOSE,
            ChangeKind.FIELD_MISSING: EvolutionAction.PROPOSE,
        },
        False,
        ReaderSet.unknown(),
    ),
    ("manual-bootstrap", EvolutionPreset.MANUAL, {}, True, ReaderSet.unknown()),
    ("additive-bootstrap", EvolutionPreset.ADDITIVE, {}, True, ReaderSet.unknown()),
    ("strict-bootstrap", EvolutionPreset.STRICT, {}, True, ReaderSet.unknown()),
    ("auto-bootstrap", EvolutionPreset.AUTO, {}, True, ATHENA),
]

OVERRIDE_POLICIES = [
    pytest.param(
        EvolutionPolicy.from_preset(preset, overrides, bootstrap, readers),
        id=policy_id,
    )
    for policy_id, preset, overrides, bootstrap, readers in OVERRIDE_RECIPES
]
POLICIES = [*PRESET_POLICIES, *OVERRIDE_POLICIES]
UNKNOWN_READER_POLICIES = [
    pytest.param(EvolutionPolicy.from_preset(preset), id=preset.value)
    for preset in EvolutionPreset
]
MISSING_QUARANTINED = EvolutionPolicy.from_preset(
    EvolutionPreset.MANUAL,
    {
        ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE,
        ChangeKind.FIELD_MISSING: EvolutionAction.QUARANTINE,
    },
)


@dataclass(frozen=True, slots=True)
class PartialCase:
    table: Schema
    bottoms: Schema
    completed: Schema
    narrower: tuple[SchemaChange, ...]


@dataclass(frozen=True, slots=True)
class NoMatchCase:
    table: Schema
    bottoms: Schema


def anchored(**columns: HiveType) -> Schema:
    return Schema((ANCHOR_COLUMN, *schema_of(**columns).columns))


PARTIAL_CASES_BY_ID = {
    "missing-columns": PartialCase(
        anchored(id=BIGINT, name=STRING, note=STRING),
        schema_of(id=NULL_TYPE),
        anchored(id=NULL_TYPE, name=STRING, note=STRING),
        (narrower("id", BIGINT),),
    ),
    "missing-struct-field": PartialCase(
        anchored(detail=DETAIL),
        schema_of(detail=struct_of(a=NULL_TYPE)),
        anchored(detail=struct_of(a=NULL_TYPE, b=INT)),
        (narrower("detail.a", STRING),),
    ),
    "missing-nested-struct-fields": PartialCase(
        anchored(detail=struct_of(inner=struct_of(x=STRING, y=INT), label=INT)),
        schema_of(detail=struct_of(inner=struct_of(x=NULL_TYPE))),
        anchored(detail=struct_of(inner=struct_of(x=NULL_TYPE, y=INT), label=INT)),
        (narrower("detail.inner.x", STRING),),
    ),
    "missing-element-field": PartialCase(
        anchored(lines=ArrayType(struct_of(sku=STRING, quantity=INT))),
        schema_of(lines=ArrayType(struct_of(sku=NULL_TYPE))),
        anchored(lines=ArrayType(struct_of(sku=NULL_TYPE, quantity=INT))),
        (narrower("lines.element.sku", STRING),),
    ),
    "missing-value-field": PartialCase(
        anchored(attrs=MapType(STRING, struct_of(x=INT, y=INT))),
        schema_of(attrs=MapType(STRING, struct_of(x=NULL_TYPE))),
        anchored(attrs=MapType(STRING, struct_of(x=NULL_TYPE, y=INT))),
        (narrower("attrs.value.x", INT),),
    ),
    "new-column-beside-a-match": PartialCase(
        anchored(id=BIGINT, name=STRING),
        schema_of(id=NULL_TYPE, extra=NULL_TYPE),
        anchored(id=NULL_TYPE, name=STRING, extra=NULL_TYPE),
        (narrower("id", BIGINT),),
    ),
    "new-field-beside-a-match": PartialCase(
        anchored(detail=struct_of(a=STRING)),
        schema_of(detail=struct_of(a=NULL_TYPE, extra=NULL_TYPE)),
        anchored(detail=struct_of(a=NULL_TYPE, extra=NULL_TYPE)),
        (narrower("detail.a", STRING),),
    ),
    "matches-missing-and-new-names-together": PartialCase(
        anchored(id=BIGINT, detail=DETAIL, tags=TAGS),
        schema_of(
            id=NULL_TYPE,
            detail=struct_of(a=NULL_TYPE, extra=NULL_TYPE),
            other=NULL_TYPE,
        ),
        anchored(
            id=NULL_TYPE,
            detail=struct_of(a=NULL_TYPE, b=INT, extra=NULL_TYPE),
            tags=TAGS,
            other=NULL_TYPE,
        ),
        (narrower("id", BIGINT), narrower("detail.a", STRING)),
    ),
}
PARTIAL_CASES = [
    pytest.param(case, id=name) for name, case in PARTIAL_CASES_BY_ID.items()
]

NO_MATCH_CASES_BY_ID = {
    "new-column-names": NoMatchCase(
        anchored(id=BIGINT), schema_of(note=NULL_TYPE, memo=NULL_TYPE)
    ),
    "new-field-name": NoMatchCase(
        anchored(detail=struct_of(a=STRING)),
        schema_of(detail=struct_of(extra=NULL_TYPE)),
    ),
    "new-field-name-in-an-element": NoMatchCase(
        anchored(lines=LINES), schema_of(lines=ArrayType(struct_of(note=NULL_TYPE)))
    ),
    "struct-where-the-catalog-has-a-scalar": NoMatchCase(
        anchored(detail=STRING), schema_of(detail=struct_of(a=NULL_TYPE))
    ),
    "map-where-the-catalog-has-an-array": NoMatchCase(
        anchored(tags=TAGS), schema_of(tags=MapType(STRING, NULL_TYPE))
    ),
    "array-where-the-catalog-has-a-map": NoMatchCase(
        anchored(attrs=ATTRS), schema_of(attrs=ArrayType(NULL_TYPE))
    ),
    "array-where-the-catalog-has-a-struct": NoMatchCase(
        anchored(detail=DETAIL), schema_of(detail=ArrayType(NULL_TYPE))
    ),
}
NO_MATCH_CASES = [
    pytest.param(case, id=name) for name, case in NO_MATCH_CASES_BY_ID.items()
]


def arrow_type_of(hive_type: HiveType, null_type: pa.DataType) -> pa.DataType:
    match hive_type:
        case NullType():
            return null_type
        case PrimitiveType(name=name):
            return ARROW_PRIMITIVES[name]
        case ArrayType(element=element):
            return pa.list_(arrow_type_of(element, null_type))
        case MapType(key=key, value=value):
            return pa.map_(
                arrow_type_of(key, null_type), arrow_type_of(value, null_type)
            )
        case StructType(fields=fields):
            return pa.struct(
                [(field.name, arrow_type_of(field.type, null_type)) for field in fields]
            )
        case _:
            raise AssertionError(f"no arrow type for {hive_type}")


def arrow_schema_of(schema: Schema, null_type: pa.DataType = PLAIN_NULL) -> pa.Schema:
    return pa.schema(
        [
            (column.name, arrow_type_of(column.type, null_type))
            for column in schema.columns
        ]
    )


def null_parquet_bytes(
    schema: Schema, null_type: pa.DataType = PLAIN_NULL, *, store_schema: bool = True
) -> bytes:
    arrow_schema = arrow_schema_of(schema, null_type)
    table = pa.table(
        {field.name: pa.array([None], type=field.type) for field in arrow_schema}
    )
    buffer = io.BytesIO()
    pq.write_table(table, buffer, store_schema=store_schema)

    return buffer.getvalue()
