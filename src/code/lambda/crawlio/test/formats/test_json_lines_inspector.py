import gzip
import json
import time
import tracemalloc
import zlib
from collections.abc import Callable
from itertools import accumulate, permutations

import pytest
from crawlio.adapters.memory.byte_source import InMemoryByteSource, RangeRead
from crawlio.domain.counts import RecordCount
from crawlio.domain.file_format import Compression, InspectionLimits, JsonFormat
from crawlio.domain.identity import ETAG_GENERATION_PREFIX
from crawlio.domain.schema import Column, Schema
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.formats.json_lines import JsonLinesInspector
from crawlio.ports.byte_source import ObjectGenerationChanged
from hypothesis import example, given, settings
from hypothesis import strategies as st

type JsonScalar = str | bool | int | float
type JsonValue = JsonScalar | None
type FlatRecord = dict[str, JsonScalar]
type PairedText = tuple[str, str]
type Nesting = Callable[[int], str]
type Outcome = InspectionResult | InspectionError | RecursionError

KEY = "lake/items/part-0.json"
ETAG = "etag-first"
REPLACEMENT_ETAG = "etag-second"
FIRST_GENERATION = f"{ETAG_GENERATION_PREFIX}{ETAG}"
PLAIN = JsonFormat()
GZIPPED = JsonFormat(Compression.GZIP)
SMALL = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=200)
WIDE_HEAD = InspectionLimits(text_head_bytes=300, exact_count_max_bytes=200)
ROOMY = InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=4096)
DEEP_LIMITS = InspectionLimits(text_head_bytes=100_000, exact_count_max_bytes=100_000)
DEEP_HEAD_LIMITS = InspectionLimits(
    text_head_bytes=100_000, exact_count_max_bytes=1_000
)
SHORT_WINDOW_LIMITS = InspectionLimits(
    text_head_bytes=100, exact_count_max_bytes=100_000
)
MODERATE_DEPTH = 50
PATHOLOGICAL_DEPTH = 5000
OVERSIZED_INTEGER_DIGITS = 5000
BOMB_LIMITS = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=1_000_000)
BOMB_DECOMPRESSED_BYTES = 64_000_000
BOMB_MEMORY_BUDGET_BYTES = 16_000_000
TWENTY_BYTE_LINE = b'{"item_id": 123456}\n'
TWENTY_BYTE_CRLF_LINE = b'{"item_id": 12345}\r\n'
BYTE_ORDER_MARK = b"\xef\xbb\xbf"
GZIP_HEADER = gzip.compress(b"", mtime=0)[:10]
ITEM = '{"item_id": 1, "source": "web", "contact": {"Email": "a@example.com"}}'
SECOND_ITEM = (
    '{"item_id": 2, "source": "email", '
    '"contact": {"Email": "b@example.com", "Phone": "555"}}'
)
ITEM_ID_SCHEMA = Schema((Column.of("item_id", "bigint"),))
DEPTH_LIMIT = 100
NESTING_BELOW_ROOT = DEPTH_LIMIT - 1
BRACKET_FLOOD = DEPTH_LIMIT + 50
ESCAPED_QUOTE_PAIRS = 64_000
PROMPT_SECONDS = 1.0
WHOLE_OBJECT_ADVERSARIAL_LIMITS = InspectionLimits(
    text_head_bytes=1_000_000, exact_count_max_bytes=1_000_000
)
HEAD_ADVERSARIAL_LIMITS = InspectionLimits(
    text_head_bytes=200_000, exact_count_max_bytes=1_000
)


def jsonl(*lines: str) -> bytes:
    return "".join(f"{line}\n" for line in lines).encode()


def note_record(length: int) -> str:
    return '{"note": "' + "a" * (length - 12) + '"}'


def record_with(value: str) -> str:
    return '{"v": ' + value + "}"


def nested_arrays(depth: int) -> str:
    return "[" * depth + "1" + "]" * depth


def nested_empty_arrays(depth: int) -> str:
    return "[" * depth + "]" * depth


def nested_objects(depth: int) -> str:
    return '{"a": ' * depth + "1" + "}" * depth


def pathological_line() -> str:
    return record_with(nested_arrays(PATHOLOGICAL_DEPTH))


def nested_array_type(depth: int) -> str:
    return "array<" * depth + "bigint" + ">" * depth


def nested_struct_type(depth: int) -> str:
    return "struct<a:" * depth + "bigint" + ">" * depth


def unterminated_string_of_escaped_quotes() -> str:
    return '{"a": "' + '\\"' * ESCAPED_QUOTE_PAIRS


def gzipped(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


def stored_gzip(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=0, mtime=0)


def source_of(data: bytes) -> InMemoryByteSource:
    return InMemoryByteSource(KEY, data, ETAG)


def schema_of(*columns: tuple[str, str]) -> Schema:
    return Schema(tuple(Column.of(name, type_text) for name, type_text in columns))


def inspect_source(
    source: InMemoryByteSource,
    file_format: JsonFormat = PLAIN,
    limits: InspectionLimits = SMALL,
) -> InspectionResult:
    return JsonLinesInspector(file_format, limits).inspect(source)


def inspect_bytes(
    data: bytes,
    file_format: JsonFormat = PLAIN,
    limits: InspectionLimits = SMALL,
) -> InspectionResult:
    return inspect_source(source_of(data), file_format, limits)


def infer(*lines: str) -> Schema:
    return inspect_bytes(jsonl(*lines), limits=ROOMY).schema


def ordered(lines: list[str], is_reversed: bool) -> list[str]:
    return lines[::-1] if is_reversed else lines


BOTH_ORDERS = pytest.mark.parametrize(
    "is_reversed", [False, True], ids=["in-order", "reversed"]
)


def inspection_outcome(
    source: InMemoryByteSource,
    file_format: JsonFormat = PLAIN,
    limits: InspectionLimits = SMALL,
) -> Outcome:
    try:
        return inspect_source(source, file_format, limits)
    except (InspectionError, RecursionError) as error:
        return error


def blank_object(file_format: JsonFormat, length: int) -> bytes:
    content = b"\n" * length
    if file_format.compression is Compression.GZIP:
        return gzipped(content)

    return content


def inspect_tracing_memory(
    source: InMemoryByteSource, file_format: JsonFormat, limits: InspectionLimits
) -> tuple[InspectionResult, int]:
    tracemalloc.start()
    try:
        result = inspect_source(source, file_format, limits)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    return result, peak_bytes


SCALAR_CASES = [
    pytest.param(['{"source": "web"}'], [("source", "string")], id="string"),
    pytest.param(['{"city": "Zürich"}'], [("city", "string")], id="non-ascii-string"),
    pytest.param(['{"active": true}'], [("active", "boolean")], id="true"),
    pytest.param(['{"active": false}'], [("active", "boolean")], id="false"),
    pytest.param(
        ['{"active": true}', '{"active": false}'],
        [("active", "boolean")],
        id="booleans-are-not-integers",
    ),
    pytest.param(['{"item_id": 1}'], [("item_id", "bigint")], id="integer"),
    pytest.param(['{"item_id": 0}'], [("item_id", "bigint")], id="zero"),
    pytest.param(['{"item_id": -5}'], [("item_id", "bigint")], id="negative-integer"),
    pytest.param(['{"score": 1.5}'], [("score", "double")], id="float"),
    pytest.param(['{"score": 2.0}'], [("score", "double")], id="integral-float"),
    pytest.param(['{"score": 1e3}'], [("score", "double")], id="exponent-float"),
    pytest.param(
        ['{"n": 1}', '{"n": 2.5}'], [("n", "double")], id="integer-then-float"
    ),
    pytest.param(
        ['{"n": 2.5}', '{"n": 1}'], [("n", "double")], id="float-then-integer"
    ),
    pytest.param(['{"n": 9223372036854775807}'], [("n", "bigint")], id="largest-int64"),
    pytest.param(
        ['{"n": -9223372036854775808}'], [("n", "bigint")], id="smallest-int64"
    ),
    pytest.param(['{"n": 9223372036854775808}'], [("n", "double")], id="above-int64"),
    pytest.param(['{"n": -9223372036854775809}'], [("n", "double")], id="below-int64"),
    pytest.param(
        ['{"n": 1}', '{"n": 9223372036854775808}'],
        [("n", "double")],
        id="integer-then-above-int64",
    ),
    pytest.param(
        ['{"n": 9223372036854775808}', '{"n": 1}'],
        [("n", "double")],
        id="above-int64-then-integer",
    ),
    pytest.param(
        ['{"n": [9223372036854775808]}'],
        [("n", "array<double>")],
        id="above-int64-in-array",
    ),
    pytest.param(['{"n": NaN}'], [("n", "double")], id="not-a-number-literal"),
    pytest.param(['{"n": Infinity}'], [("n", "double")], id="infinity-literal"),
    pytest.param(
        ['{"n": -Infinity}'], [("n", "double")], id="negative-infinity-literal"
    ),
    pytest.param(
        ['{"n": 1e400}'], [("n", "double")], id="float-overflowing-to-infinity"
    ),
    pytest.param(
        ['{"n": -1e400}'],
        [("n", "double")],
        id="negative-float-overflowing-to-infinity",
    ),
    pytest.param(
        ['{"n": 1}', '{"n": NaN}'], [("n", "double")], id="integer-then-not-a-number"
    ),
    pytest.param(
        ['{"n": [NaN, 1]}'], [("n", "array<double>")], id="not-a-number-in-array"
    ),
]

ARRAY_CASES = [
    pytest.param(['{"tags": ["a", "b"]}'], [("tags", "array<string>")], id="strings"),
    pytest.param(['{"ids": [1, 2]}'], [("ids", "array<bigint>")], id="integers"),
    pytest.param(['{"flags": [true]}'], [("flags", "array<boolean>")], id="booleans"),
    pytest.param(
        ['{"ns": [1, 2.5]}'], [("ns", "array<double>")], id="integers-and-floats"
    ),
    pytest.param(['{"tags": []}'], [], id="empty-array"),
    pytest.param(['{"tags": [null]}'], [], id="single-null-element"),
    pytest.param(['{"tags": [null, null]}'], [], id="all-null-elements"),
    pytest.param(
        ['{"ids": [null, 1]}'], [("ids", "array<bigint>")], id="null-elements-ignored"
    ),
    pytest.param(
        ['{"ids": []}', '{"ids": [1]}'],
        [("ids", "array<bigint>")],
        id="empty-then-integers",
    ),
    pytest.param(
        ['{"ids": [1]}', '{"ids": []}'],
        [("ids", "array<bigint>")],
        id="integers-then-empty",
    ),
    pytest.param(
        ['{"ids": [1]}', '{"ids": [2.5]}'],
        [("ids", "array<double>")],
        id="elements-merge-across-lines",
    ),
    pytest.param(
        ['{"grid": [[1], [2, 3]]}'],
        [("grid", "array<array<bigint>>")],
        id="nested-arrays",
    ),
    pytest.param(['{"grid": [[]]}'], [], id="nested-empty-array"),
    pytest.param(
        ['{"items": [{"sku": "a"}, {"qty": 2}]}'],
        [("items", "array<struct<sku:string,qty:bigint>>")],
        id="structs-merge-within-an-array",
    ),
    pytest.param(
        ['{"items": [{"sku": "a"}]}', '{"items": [{"qty": 2}]}'],
        [("items", "array<struct<sku:string,qty:bigint>>")],
        id="structs-merge-across-lines",
    ),
    pytest.param(
        ['{"items": [{"SKU": "a"}, {"sku": "b"}]}'],
        [("items", "array<struct<SKU:string>>")],
        id="struct-fields-merge-ignoring-case",
    ),
    pytest.param(['{"xs": [{}]}'], [], id="empty-struct"),
    pytest.param(['{"xs": [{"a": null}]}'], [], id="null-only-struct"),
    pytest.param(
        ['{"g": [[1], [2.5]]}'],
        [("g", "array<array<double>>")],
        id="nested-arrays-merge-element-types",
    ),
    pytest.param(
        ['{"g": [[1], []]}'],
        [("g", "array<array<bigint>>")],
        id="nested-array-beside-empty-array",
    ),
    pytest.param(
        ['{"g": [[1], ["a"]]}'],
        [("g", "array<array<string>>")],
        id="nested-array-element-conflict",
    ),
    pytest.param(
        ['{"g": [[1]]}', '{"g": [[2.5]]}'],
        [("g", "array<array<double>>")],
        id="nested-arrays-merge-across-lines",
    ),
    pytest.param(
        ['{"g": [[[1]]]}', '{"g": [[["a"]]]}'],
        [("g", "array<array<array<string>>>")],
        id="three-level-arrays-merge-across-lines",
    ),
    pytest.param(
        ['{"xs": [[1], 2]}'], [("xs", "array<string>")], id="array-element-vs-scalar"
    ),
    pytest.param(
        ['{"xs": [1, {"a": 1}]}'],
        [("xs", "array<string>")],
        id="scalar-then-struct-elements",
    ),
    pytest.param(
        ['{"xs": [{"a": 1}, "x"]}'],
        [("xs", "array<string>")],
        id="struct-then-scalar-elements",
    ),
    pytest.param(
        ['{"xs": [[1], {"a": 1}]}'],
        [("xs", "array<string>")],
        id="array-then-struct-elements",
    ),
    pytest.param(
        ['{"xs": [{"a": 1}]}', '{"xs": [1]}'],
        [("xs", "array<string>")],
        id="struct-elements-then-scalar-elements-across-lines",
    ),
    pytest.param(
        ['{"xs": [null, {"a": 1}]}'],
        [("xs", "array<struct<a:bigint>>")],
        id="null-element-beside-struct",
    ),
    pytest.param(
        ['{"xs": [{}, {"a": 1}]}'],
        [("xs", "array<struct<a:bigint>>")],
        id="empty-struct-element-beside-populated-struct",
    ),
    pytest.param(
        ['{"xs": [{"a": null}, {"b": 1}]}'],
        [("xs", "array<struct<b:bigint>>")],
        id="null-only-field-dropped-beside-populated-struct",
    ),
    pytest.param(
        ['{"xs": [{}]}', '{"xs": [{"a": 1}]}'],
        [("xs", "array<struct<a:bigint>>")],
        id="empty-struct-elements-then-populated-across-lines",
    ),
    pytest.param(['{"xs": [[{}]]}'], [], id="nested-empty-struct"),
    pytest.param(['{"xs": [{}, {"a": null}]}'], [], id="empty-and-null-only-structs"),
    pytest.param(['{"xs": [null, []]}'], [], id="null-element-beside-empty-array"),
    pytest.param(
        ['{"xs": [{}]}', '{"xs": [{"a": null}]}'],
        [],
        id="empty-and-null-only-structs-across-lines",
    ),
    pytest.param(
        ['{"grid": [[], [{}]]}'], [], id="empty-array-beside-array-of-empty-struct"
    ),
    pytest.param(
        ['{"xs": [{"a": null, "b": []}, {"c": 1}]}'],
        [("xs", "array<struct<c:bigint>>")],
        id="every-incomplete-field-dropped-inside-an-array-of-structs",
    ),
    pytest.param(
        ['{"xs": [{"a": null}]}', '{"xs": [{"b": 1}]}'],
        [("xs", "array<struct<b:bigint>>")],
        id="null-only-field-dropped-beside-populated-struct-across-lines",
    ),
    pytest.param(
        ['{"xs": [[{"a": null}]]}'], [], id="null-only-struct-in-nested-arrays"
    ),
    pytest.param(
        ['{"xs": [[{"a": null, "b": 1}]]}'],
        [("xs", "array<array<struct<b:bigint>>>")],
        id="null-only-field-dropped-in-nested-arrays-of-structs",
    ),
    pytest.param(
        ['{"xs": [{"a": {"b": null}, "c": 1}]}'],
        [("xs", "array<struct<c:bigint>>")],
        id="null-only-nested-struct-dropped-inside-an-array-of-structs",
    ),
]

STRUCT_CASES = [
    pytest.param(
        ['{"contact": {"Email": "a@example.com"}}'],
        [("contact", "struct<Email:string>")],
        id="single-field",
    ),
    pytest.param(
        ['{"Contact": {"Email": "a", "phoneNumber": 1}}'],
        [("contact", "struct<Email:string,phoneNumber:bigint>")],
        id="top-level-lowercased-nested-verbatim",
    ),
    pytest.param(
        ['{"contact": {"Email": "a"}}', '{"contact": {"Phone": 1, "Email": "b"}}'],
        [("contact", "struct<Email:string,Phone:bigint>")],
        id="fields-union-in-first-seen-order",
    ),
    pytest.param(
        ['{"a": {"b": {"C": [1]}}}'],
        [("a", "struct<b:struct<C:array<bigint>>>")],
        id="deeply-nested",
    ),
    pytest.param(
        ['{"m": {"v": 1}}', '{"m": {"v": 2.5}}'],
        [("m", "struct<v:double>")],
        id="field-types-merge",
    ),
    pytest.param(
        ['{"contact": {"Email": "a"}}', '{"contact": {"EMAIL": "b", "phone": "1"}}'],
        [("contact", "struct<Email:string,phone:string>")],
        id="nested-fields-merge-ignoring-case-keeping-first-spelling",
    ),
    pytest.param(
        ['{"contact": {"email": "a"}}', '{"contact": {"Email": "b"}}'],
        [("contact", "struct<email:string>")],
        id="first-seen-spelling-wins-whichever-it-is",
    ),
    pytest.param(
        ['{"contact": {"Email": "a", "EMAIL": 1}}'],
        [("contact", "struct<Email:string>")],
        id="spellings-merge-within-one-object",
    ),
    pytest.param(
        ['{"contact": {"Email": null, "EMAIL": "a"}}'],
        [("contact", "struct<EMAIL:string>")],
        id="null-spelling-never-wins-over-the-typed-spelling-within-one-object",
    ),
    pytest.param(
        ['{"a": {"B": {"X": 1}}}', '{"a": {"b": {"x": 2, "Y": 3}}}'],
        [("a", "struct<B:struct<X:bigint,Y:bigint>>")],
        id="case-insensitive-merge-at-every-depth",
    ),
    pytest.param(
        [ITEM, SECOND_ITEM],
        [
            ("item_id", "bigint"),
            ("source", "string"),
            ("contact", "struct<Email:string,Phone:string>"),
        ],
        id="items",
    ),
]

NULL_CASES = [
    pytest.param(['{"note": null}'], [], id="null-only-key"),
    pytest.param(['{"note": null}', '{"note": null}'], [], id="null-only-lines"),
    pytest.param(
        ['{"n": null}', '{"n": 1}'], [("n", "bigint")], id="null-then-typed-value"
    ),
    pytest.param(
        ['{"n": 1}', '{"n": null}'], [("n", "bigint")], id="typed-value-then-null"
    ),
    pytest.param(
        ['{"a": null, "b": 1}'], [("b", "bigint")], id="null-beside-typed-key"
    ),
    pytest.param(
        ['{"a": null, "b": null, "c": 1, "d": null}'],
        [("c", "bigint")],
        id="null-keys-around-a-typed-key",
    ),
    pytest.param(
        ['{"c": {"fax": null, "Email": "a"}}'],
        [("c", "struct<Email:string>")],
        id="null-only-struct-field",
    ),
    pytest.param(
        ['{"c": {"v": null, "w": 1}}', '{"c": {"v": 2}}'],
        [("c", "struct<w:bigint,v:bigint>")],
        id="null-struct-field-typed-on-a-later-line-is-appended",
    ),
    pytest.param(['{"meta": {}}'], [], id="empty-struct"),
    pytest.param(['{"meta": {"a": null}}'], [], id="struct-with-only-nulls"),
    pytest.param(
        ['{"meta": {}}', '{"meta": {"a": 1}}'],
        [("meta", "struct<a:bigint>")],
        id="empty-struct-then-populated",
    ),
    pytest.param(
        ['{"meta": {"a": 1}}', '{"meta": {}}'],
        [("meta", "struct<a:bigint>")],
        id="populated-then-empty-struct",
    ),
    pytest.param(
        ['{"meta": {"a": null}}', '{"meta": {"a": 1}}'],
        [("meta", "struct<a:bigint>")],
        id="null-struct-then-populated",
    ),
    pytest.param(
        ['{"meta": {"a": null}}', '{"meta": {"b": 1}}'],
        [("meta", "struct<b:bigint>")],
        id="null-only-field-beside-another-field-typed-on-a-later-line",
    ),
    pytest.param(['{"meta": {}}', '{"meta": null}'], [], id="empty-struct-then-null"),
    pytest.param(
        ['{"meta": {}}', '{"meta": {"a": null}}'],
        [],
        id="empty-struct-then-null-only-struct",
    ),
    pytest.param(
        ['{"m": {"a": 1}}', '{"m": null}', '{"m": {"b": 2}}'],
        [("m", "struct<a:bigint,b:bigint>")],
        id="struct-null-struct",
    ),
    pytest.param(
        ['{"xs": [1]}', '{"xs": null}', '{"xs": [2.5]}'],
        [("xs", "array<double>")],
        id="array-null-array",
    ),
    pytest.param(
        ['{"f": true}', '{"f": null}', '{"f": false}'],
        [("f", "boolean")],
        id="boolean-null-boolean",
    ),
    pytest.param(
        ['{"v": 1}', '{"v": null}', '{"v": "a"}'],
        [("v", "string")],
        id="null-between-conflicting-values",
    ),
    pytest.param(['{"a": {"b": {}}}'], [], id="struct-holding-only-an-empty-struct"),
    pytest.param(
        ['{"a": {"b": {"c": null}}}'], [], id="struct-holding-only-a-null-only-struct"
    ),
    pytest.param(
        ['{"a": {"b": {}, "c": 1}}'],
        [("a", "struct<c:bigint>")],
        id="empty-struct-field-beside-typed-field",
    ),
    pytest.param(
        ['{"a": {"b": {}}}', '{"a": {"b": {"c": 1}}}'],
        [("a", "struct<b:struct<c:bigint>>")],
        id="empty-struct-field-then-populated",
    ),
    pytest.param(
        ['{"a": {"b": {"c": null}, "d": 1}}'],
        [("a", "struct<d:bigint>")],
        id="null-only-struct-field-beside-typed-field",
    ),
    pytest.param(
        ['{"a": {"b": {"c": null, "e": "x"}, "d": null}}'],
        [("a", "struct<b:struct<e:string>>")],
        id="null-only-field-dropped-inside-a-nested-struct",
    ),
    pytest.param(
        ['{"a": {"b": {"c": {"d": null}}, "e": 1}}'],
        [("a", "struct<e:bigint>")],
        id="null-only-struct-three-levels-deep-dropped",
    ),
    pytest.param(
        ['{"c": {"tags": [], "n": 1}}'],
        [("c", "struct<n:bigint>")],
        id="empty-array-field-beside-typed-field",
    ),
    pytest.param(
        ['{"c": {"tags": [], "n": 1}}', '{"c": {"tags": ["x"]}}'],
        [("c", "struct<n:bigint,tags:array<string>>")],
        id="empty-array-field-then-populated-is-appended",
    ),
    pytest.param(
        ['{"c": {"tags": [null], "grid": [[]], "meta": {}}}'],
        [],
        id="struct-holding-only-fields-without-type-evidence",
    ),
    pytest.param(
        ['{"a": null, "m": {"x": null, "y": 1}, "z": []}'],
        [("m", "struct<y:bigint>")],
        id="only-the-column-with-type-evidence-survives",
    ),
]

CONFLICTS = [
    ("string-vs-integer", '"text"', "1"),
    ("string-vs-float", '"text"', "1.5"),
    ("string-vs-boolean", '"text"', "true"),
    ("boolean-vs-integer", "true", "1"),
    ("boolean-vs-float", "true", "1.5"),
    ("struct-vs-array", '{"a": 1}', '["x"]'),
    ("integer-vs-struct", "1", '{"a": 1}'),
    ("string-vs-struct", '"text"', '{"a": 1}'),
    ("boolean-vs-struct", "true", '{"a": 1}'),
    ("array-vs-integer", '["x"]', "1"),
    ("array-vs-string", '["x"]', '"text"'),
    ("array-vs-boolean", '["x"]', "true"),
]
CONFLICT_CASES = [
    pytest.param(first, second, id=name) for name, first, second in CONFLICTS
] + [
    pytest.param(second, first, id=f"{name}-reversed")
    for name, first, second in CONFLICTS
]

NESTED_CONFLICT_CASES = [
    pytest.param(
        ['{"v": 1}', '{"v": "a"}', '{"v": 2}'],
        [("v", "string")],
        id="string-stays-string-after-a-later-integer",
    ),
    pytest.param(
        ['{"v": {"a": 1}}', '{"v": 1}', '{"v": {"a": 2}}'],
        [("v", "string")],
        id="conflict-is-not-undone-by-a-later-struct",
    ),
    pytest.param(
        ['{"v": [1]}', '{"v": 1}', '{"v": [2]}'],
        [("v", "string")],
        id="conflict-is-not-undone-by-a-later-array",
    ),
    pytest.param(
        ['{"c": {"v": 1}}', '{"c": {"v": "a"}}'],
        [("c", "struct<v:string>")],
        id="struct-field-conflict",
    ),
    pytest.param(
        ['{"xs": [1]}', '{"xs": ["a"]}'],
        [("xs", "array<string>")],
        id="array-element-conflict-across-lines",
    ),
    pytest.param(
        ['{"xs": ["a", 1]}'], [("xs", "array<string>")], id="array-element-conflict"
    ),
    pytest.param(
        ['{"xs": [{"a": 1}, {"a": "x"}]}'],
        [("xs", "array<struct<a:string>>")],
        id="struct-field-conflict-inside-an-array",
    ),
    pytest.param(
        ['{"ID": 1}', '{"id": "x"}'],
        [("id", "string")],
        id="conflict-between-top-level-spellings",
    ),
    pytest.param(
        ['{"v": []}', '{"v": "x"}', '{"v": [1]}'],
        [("v", "string")],
        id="empty-array-conflict-is-not-undone-by-a-later-array",
    ),
    pytest.param(
        ['{"v": {}}', '{"v": 5}', '{"v": {"a": 1}}'],
        [("v", "string")],
        id="empty-struct-conflict-is-not-undone-by-a-later-struct",
    ),
]

UNTYPED_BESIDE_SCALAR_VALUES = [
    ("empty-array-beside-a-string", "[]", '"text"', "string"),
    ("empty-array-beside-an-integer", "[]", "5", "bigint"),
    ("empty-array-beside-a-boolean", "[]", "true", "boolean"),
    ("empty-struct-beside-an-integer", "{}", "5", "bigint"),
    ("empty-struct-beside-a-string", "{}", '"text"', "string"),
    ("empty-struct-beside-a-boolean", "{}", "true", "boolean"),
    ("null-only-struct-beside-an-integer", '{"a": null}', "1", "bigint"),
    ("null-element-array-beside-a-boolean", "[null]", "true", "boolean"),
    ("null-element-array-beside-a-string", "[null]", '"text"', "string"),
    ("nested-empty-array-beside-a-string", "[[]]", '"text"', "string"),
    ("nested-empty-array-beside-an-integer", "[[]]", "5", "bigint"),
    ("array-of-an-empty-struct-beside-a-float", "[{}]", "1.5", "double"),
    ("struct-of-an-empty-array-beside-an-integer", '{"w": []}', "5", "bigint"),
]
UNTYPED_BESIDE_SCALAR_CASES = [
    pytest.param(untyped, scalar, hive_type, id=name)
    for name, untyped, scalar, hive_type in UNTYPED_BESIDE_SCALAR_VALUES
]

UNTYPED_AND_SCALAR_MIXES = [
    ("empty-array-empty-struct-integer", ["[]", "{}", "5"], "bigint"),
    ("empty-array-null-element-array-boolean", ["[]", "[null]", "true"], "boolean"),
    ("empty-struct-null-only-struct-float", ["{}", '{"a": null}', "1.5"], "double"),
    ("null-empty-array-string", ["null", "[]", '"text"'], "string"),
    ("nested-empty-array-empty-struct-integer", ["[[]]", "{}", "5"], "bigint"),
    ("empty-array-integer-integer", ["[]", "5", "7"], "bigint"),
    ("empty-array-empty-struct-null-integer", ["[]", "{}", "null", "5"], "bigint"),
]
UNTYPED_AND_SCALAR_MIX_CASES = [
    pytest.param(list(order), hive_type, id=f"{name}-order-{position}")
    for name, values, hive_type in UNTYPED_AND_SCALAR_MIXES
    for position, order in enumerate(permutations(values))
]

TYPED_CLASH_MIXES = [
    ("array-integer-empty-struct", ["[1]", "5", "{}"]),
    ("array-struct-empty-array", ["[1]", '{"w": 1}', "[]"]),
    ("empty-array-struct-integer", ["[]", '{"w": 1}', "5"]),
    ("array-string-empty-struct-null", ["[1]", '"text"', "{}", "null"]),
]
TYPED_CLASH_MIX_CASES = [
    pytest.param(list(order), id=f"{name}-order-{position}")
    for name, values in TYPED_CLASH_MIXES
    for position, order in enumerate(permutations(values))
]

SCALAR_BESIDE_NESTED_UNTYPED_CASES = [
    pytest.param(
        ['{"a": {"b": []}}', '{"a": {"b": 5}}'],
        [("a", "struct<b:bigint>")],
        id="struct-field-holding-an-empty-array-and-an-integer",
    ),
    pytest.param(
        ['{"a": {"b": {}}}', '{"a": {"b": true}}'],
        [("a", "struct<b:boolean>")],
        id="struct-field-holding-an-empty-struct-and-a-boolean",
    ),
    pytest.param(
        ['{"a": {"b": {"c": []}}}', '{"a": {"b": {"c": 5}}}'],
        [("a", "struct<b:struct<c:bigint>>")],
        id="doubly-nested-field-holding-an-empty-array-and-an-integer",
    ),
    pytest.param(
        ['{"a": {"b": [null]}}', '{"a": {"b": 1.5}}'],
        [("a", "struct<b:double>")],
        id="struct-field-holding-a-null-element-array-and-a-float",
    ),
    pytest.param(
        ['{"c": {"v": []}}', '{"c": {"v": "x"}}'],
        [("c", "struct<v:string>")],
        id="struct-field-holding-an-empty-array-and-a-string",
    ),
    pytest.param(
        ['{"c": {"a": [], "b": null}}', '{"c": {"a": 1}}'],
        [("c", "struct<a:bigint>")],
        id="struct-field-holding-an-empty-array-beside-a-null-only-field",
    ),
    pytest.param(
        ['{"g": [[]]}', '{"g": [1]}'],
        [("g", "array<bigint>")],
        id="nested-empty-array-elements-and-integer-elements-across-lines",
    ),
    pytest.param(
        ['{"xs": [{}]}', '{"xs": ["x"]}'],
        [("xs", "array<string>")],
        id="empty-struct-elements-and-string-elements-across-lines",
    ),
    pytest.param(
        ['{"xs": [[], 1]}'],
        [("xs", "array<bigint>")],
        id="empty-array-element-then-an-integer-element",
    ),
    pytest.param(
        ['{"xs": [1, []]}'],
        [("xs", "array<bigint>")],
        id="integer-element-then-an-empty-array-element",
    ),
    pytest.param(
        ['{"xs": [{}, 1]}'],
        [("xs", "array<bigint>")],
        id="empty-struct-element-then-an-integer-element",
    ),
    pytest.param(
        ['{"xs": [true, {}]}'],
        [("xs", "array<boolean>")],
        id="boolean-element-then-an-empty-struct-element",
    ),
    pytest.param(
        ['{"xs": [[], "x"]}'],
        [("xs", "array<string>")],
        id="empty-array-element-then-a-string-element",
    ),
    pytest.param(
        ['{"xs": [{"b": []}, {"b": 5}]}'],
        [("xs", "array<struct<b:bigint>>")],
        id="struct-field-inside-an-array-holding-an-empty-array-and-an-integer",
    ),
]

UNTYPED_CONTAINER_CASES = [
    pytest.param(['{"v": []}', '{"v": {}}'], id="empty-array-and-empty-struct"),
    pytest.param(
        ['{"v": [[]]}', '{"v": [{}]}'],
        id="nested-empty-array-and-array-of-an-empty-struct",
    ),
    pytest.param(
        ['{"v": {"w": []}}', '{"v": {"w": {}}}'],
        id="field-holding-an-empty-array-and-field-holding-an-empty-struct",
    ),
    pytest.param(
        ['{"v": null}', '{"v": []}', '{"v": {}}'],
        id="null-empty-array-and-empty-struct",
    ),
    pytest.param(
        ['{"v": {"w": null}}', '{"v": []}'], id="null-only-struct-and-empty-array"
    ),
    pytest.param(
        ['{"v": [{"w": []}]}', '{"v": [{"w": {}}]}'],
        id="array-of-structs-holding-an-empty-array-and-an-empty-struct",
    ),
    pytest.param(
        ['{"v": [[], {}]}'], id="empty-array-element-then-empty-struct-element"
    ),
    pytest.param(
        ['{"v": [{}, []]}'], id="empty-struct-element-then-empty-array-element"
    ),
]
TYPED_BESIDE_UNTYPED_CONTAINER_CASES = [
    pytest.param(
        ['{"c": {"x": 1, "w": []}}', '{"c": {"x": 2, "w": {}}}'],
        [("c", "struct<x:bigint>")],
        id="field-seen-only-as-untyped-containers-beside-a-typed-field",
    ),
    pytest.param(
        ['{"v": [], "n": 1}', '{"v": {}, "n": 2}'],
        [("n", "bigint")],
        id="column-seen-only-as-untyped-containers-beside-a-typed-column",
    ),
    pytest.param(
        ['{"v": []}', '{"v": {"w": 1}}'],
        [("v", "struct<w:bigint>")],
        id="empty-array-and-populated-struct",
    ),
    pytest.param(
        ['{"v": {}}', '{"v": [1]}'],
        [("v", "array<bigint>")],
        id="empty-struct-and-populated-array",
    ),
    pytest.param(
        ['{"v": {}}', '{"v": ["x"]}'],
        [("v", "array<string>")],
        id="empty-struct-and-array-of-strings",
    ),
    pytest.param(
        ['{"v": {"w": null}}', '{"v": [1]}'],
        [("v", "array<bigint>")],
        id="null-only-struct-and-populated-array",
    ),
    pytest.param(
        ['{"v": {}}', '{"v": []}', '{"v": [1]}'],
        [("v", "array<bigint>")],
        id="empty-struct-and-empty-array-and-populated-array",
    ),
    pytest.param(
        ['{"v": [[]]}', '{"v": [{"w": 1}]}'],
        [("v", "array<struct<w:bigint>>")],
        id="nested-empty-array-and-array-of-a-populated-struct",
    ),
    pytest.param(
        ['{"v": [[], {"w": 1}]}'],
        [("v", "array<struct<w:bigint>>")],
        id="empty-array-element-beside-a-populated-struct-element",
    ),
    pytest.param(
        ['{"v": [{"w": 1}, []]}'],
        [("v", "array<struct<w:bigint>>")],
        id="populated-struct-element-beside-an-empty-array-element",
    ),
    pytest.param(
        ['{"v": [{}, [1]]}'],
        [("v", "array<array<bigint>>")],
        id="empty-struct-element-beside-a-populated-array-element",
    ),
    pytest.param(
        ['{"c": {"w": []}}', '{"c": {"w": {"x": 1}}}'],
        [("c", "struct<w:struct<x:bigint>>")],
        id="struct-field-holding-an-empty-array-and-a-populated-struct",
    ),
]
TYPED_CONTAINER_CONFLICT_CASES = [
    pytest.param(
        ['{"v": [1]}', '{"v": {"w": 1}}'],
        [("v", "string")],
        id="populated-array-and-populated-struct",
    ),
    pytest.param(
        ['{"v": [1]}', '{"v": {}}', '{"v": {"w": 1}}'],
        [("v", "string")],
        id="empty-struct-between-a-populated-array-and-a-populated-struct",
    ),
    pytest.param(
        ['{"v": {"w": 1}}', '{"v": []}', '{"v": [1]}'],
        [("v", "string")],
        id="empty-array-between-a-populated-struct-and-a-populated-array",
    ),
    pytest.param(
        ['{"c": {"w": [1]}}', '{"c": {"w": {"x": 1}}}'],
        [("c", "struct<w:string>")],
        id="struct-field-holding-an-array-and-a-struct",
    ),
    pytest.param(
        ['{"v": [[1]]}', '{"v": [{"w": 1}]}'],
        [("v", "array<string>")],
        id="array-elements-of-an-array-and-a-struct-across-lines",
    ),
    pytest.param(
        ['{"v": [[1], {"w": 1}]}'],
        [("v", "array<string>")],
        id="array-element-beside-a-struct-element",
    ),
]

COLUMN_CASES = [
    pytest.param(
        ['{"b": 1}', '{"a": 1, "b": 2}', '{"c": 1}'],
        [("b", "bigint"), ("a", "bigint"), ("c", "bigint")],
        id="columns-in-first-seen-order",
    ),
    pytest.param(
        ['{"ItemId": 1, "SOURCE": "web"}'],
        [("itemid", "bigint"), ("source", "string")],
        id="top-level-names-lowercased",
    ),
    pytest.param(
        ['{"Item_Id": 1}', '{"item_id": 2}'],
        [("item_id", "bigint")],
        id="spellings-merge-across-lines",
    ),
    pytest.param(
        ['{"Id": 1, "id": 2.5}'],
        [("id", "double")],
        id="spellings-merge-within-one-line",
    ),
    pytest.param(
        ['{"Id": null, "id": 2.5}'],
        [("id", "double")],
        id="null-spelling-merges-with-typed-spelling-within-one-line",
    ),
    pytest.param(
        ['{"Item Id": 1, "x-y": 2}'],
        [("item id", "bigint"), ("x-y", "bigint")],
        id="top-level-names-need-not-be-hive-identifiers",
    ),
    pytest.param(
        ['{"caf\\u00e9": 1}'],
        [("café", "bigint")],
        id="unicode-escape-in-a-top-level-key",
    ),
    pytest.param(['{"Café": 1}'], [("café", "bigint")], id="non-ascii-top-level-key"),
    pytest.param(
        ['{"\\u00c9T\\u00c9": 1}', '{"\\u00e9t\\u00e9": 2.5}'],
        [("été", "double")],
        id="non-ascii-spellings-merge-ignoring-case",
    ),
]

FIRST_TYPED_OCCURRENCE_CASES = [
    pytest.param(
        ['{"b": null, "a": 1}', '{"b": 2}'],
        [("a", "bigint"), ("b", "bigint")],
        id="null-column-takes-its-first-typed-position",
    ),
    pytest.param(
        ['{"a": 1, "b": null}', '{"c": 1, "b": 2}'],
        [("a", "bigint"), ("c", "bigint"), ("b", "bigint")],
        id="null-column-is-appended-after-a-later-typed-column",
    ),
    pytest.param(
        ['{"A": null, "b": 1}', '{"a": 2}'],
        [("b", "bigint"), ("a", "bigint")],
        id="null-column-takes-its-first-typed-position-ignoring-case",
    ),
    pytest.param(
        ['{"x": [], "y": 1}', '{"x": [2]}'],
        [("y", "bigint"), ("x", "array<bigint>")],
        id="empty-array-column-takes-its-first-typed-position",
    ),
    pytest.param(
        ['{"m": {}, "n": 1}', '{"m": {"a": 1}}'],
        [("n", "bigint"), ("m", "struct<a:bigint>")],
        id="empty-struct-column-takes-its-first-typed-position",
    ),
    pytest.param(
        ['{"c": {"EMAIL": null}}', '{"c": {"Email": "a"}}'],
        [("c", "struct<Email:string>")],
        id="null-field-takes-its-first-typed-spelling",
    ),
    pytest.param(
        ['{"c": {"b": null, "a": 1}}', '{"c": {"b": 2}}'],
        [("c", "struct<a:bigint,b:bigint>")],
        id="null-field-takes-its-first-typed-position",
    ),
    pytest.param(
        ['{"c": {"Sub": {}}}', '{"c": {"sub": {"x": 1}}}'],
        [("c", "struct<sub:struct<x:bigint>>")],
        id="empty-struct-field-takes-its-first-typed-spelling",
    ),
    pytest.param(
        ['{"xs": [{"B": null, "a": 1}, {"b": 2}]}'],
        [("xs", "array<struct<a:bigint,b:bigint>>")],
        id="null-field-takes-its-first-typed-spelling-and-position-inside-an-array",
    ),
    pytest.param(
        ['{"xs": [{"B": null}]}', '{"xs": [{"a": 1, "b": 2}]}'],
        [("xs", "array<struct<a:bigint,b:bigint>>")],
        id="null-field-takes-its-first-typed-spelling-and-position-across-lines",
    ),
    pytest.param(
        ['{"a": {"y": [], "x": 1}}', '{"a": {"y": 2}}'],
        [("a", "struct<x:bigint,y:bigint>")],
        id="empty-array-field-is-ordered-by-the-line-that-types-it",
    ),
    pytest.param(
        ['{"a": {"y": 2}}', '{"a": {"y": [], "x": 1}}'],
        [("a", "struct<y:bigint,x:bigint>")],
        id="typed-field-keeps-its-earlier-line-position-before-a-later-sibling",
    ),
    pytest.param(
        ['{"a": [{"y": [], "x": 1}]}', '{"a": [{"y": 2}]}'],
        [("a", "array<struct<x:bigint,y:bigint>>")],
        id="empty-array-field-is-ordered-by-the-line-that-types-it-inside-an-array",
    ),
    pytest.param(
        ['{"a": [{"y": 2}]}', '{"a": [{"y": [], "x": 1}]}'],
        [("a", "array<struct<y:bigint,x:bigint>>")],
        id="typed-field-keeps-its-earlier-line-position-inside-an-array",
    ),
    pytest.param(
        ['{"a": [[{"y": [], "x": 1}]]}', '{"a": [[{"y": 2}]]}'],
        [("a", "array<array<struct<x:bigint,y:bigint>>>")],
        id="empty-array-field-is-ordered-by-the-line-that-types-it-in-nested-arrays",
    ),
]

UNREPRESENTABLE_FIELD_NAMES = [
    pytest.param("a b", id="space"),
    pytest.param("x-y", id="hyphen"),
    pytest.param("", id="empty"),
    pytest.param("a.b", id="dot"),
    pytest.param("a:int,b", id="would-parse-as-two-fields"),
    pytest.param("café", id="non-ascii"),
]

NOT_A_JSON_OBJECT = [
    pytest.param("[1, 2]", id="array"),
    pytest.param("42", id="number"),
    pytest.param('"text"', id="string"),
    pytest.param("null", id="null"),
    pytest.param("true", id="boolean"),
    pytest.param("not json", id="garbage"),
    pytest.param('{"item_id": 1', id="truncated-object"),
    pytest.param('{"item_id": 1} trailing', id="trailing-text"),
    pytest.param("{'item_id': 1}", id="single-quotes"),
    pytest.param('{"item_id": 1,}', id="trailing-comma"),
    pytest.param("{item_id: 1}", id="unquoted-key"),
    pytest.param('{"item_id": 1} // note', id="trailing-comment"),
    pytest.param('{"item_id": 1} {"item_id": 2}', id="two-objects-on-one-line"),
    pytest.param('{"note": "a\tb"}', id="raw-tab-inside-string"),
    pytest.param(
        '{"item_id": 1}\r{"item_id": 2}', id="bare-carriage-return-is-not-a-separator"
    ),
]

INVALID_UTF8_LINES = [
    pytest.param(b'{"name": "\xff"}\n', id="invalid-start-byte"),
    pytest.param(b'{"name": "\x80"}\n', id="lone-continuation-byte"),
    pytest.param(b'{"name": "\xc3("}\n', id="bad-continuation"),
    pytest.param(b'{"name": "\xe2\x82"}\n', id="truncated-sequence"),
    pytest.param(b'{"name": "\xc0\xaf"}\n', id="overlong-encoding"),
    pytest.param(b'{"name": "\xed\xa0\x80"}\n', id="encoded-surrogate"),
]

NO_COMPLETE_RECORD = [
    pytest.param(note_record(140).encode() + b"\n", id="long-record-within-budget"),
    pytest.param(note_record(290).encode() + b"\n", id="long-record-beyond-budget"),
    pytest.param(note_record(140).encode(), id="long-record-without-line-break"),
    pytest.param(note_record(100).encode() + b"\n", id="record-line-break-past-head"),
    pytest.param(note_record(101).encode(), id="record-one-byte-past-head"),
    pytest.param(
        b"\n" * 120 + TWENTY_BYTE_LINE,
        id="blank-lines-filling-the-head-before-a-record",
    ),
    pytest.param(b"\n" * 300, id="blank-lines-filling-the-head-of-a-large-object"),
]

BLANK_ONLY_CASES = [
    pytest.param(PLAIN, b"\n", id="single-line-break"),
    pytest.param(PLAIN, b"  \r\n\n", id="whitespace-and-carriage-return-line-feed"),
    pytest.param(PLAIN, b"\n  \n\t\n", id="blank-and-whitespace-lines"),
    pytest.param(PLAIN, b"   ", id="whitespace-without-a-line-break"),
    pytest.param(PLAIN, b"\n" * 150, id="blank-lines-filling-the-head"),
    pytest.param(PLAIN, BYTE_ORDER_MARK + b"\n", id="byte-order-mark-then-blank-line"),
    pytest.param(GZIPPED, gzipped(b"  \r\n\n"), id="gzip-whitespace-only"),
    pytest.param(GZIPPED, gzipped(b""), id="gzip-empty-content"),
    pytest.param(GZIPPED, gzipped(b"\n" * 150), id="gzip-blank-lines-filling-the-head"),
    pytest.param(PLAIN, b"\r", id="lone-carriage-return"),
    pytest.param(PLAIN, b"\r\n\r\r\n", id="carriage-return-only-lines"),
    pytest.param(PLAIN, BYTE_ORDER_MARK, id="byte-order-mark-only"),
    pytest.param(GZIPPED, gzipped(BYTE_ORDER_MARK), id="gzip-byte-order-mark-only"),
]

HEAD_ABOVE_BUDGET = InspectionLimits(text_head_bytes=8192, exact_count_max_bytes=1024)
BUDGET_ABOVE_HEAD = InspectionLimits(text_head_bytes=1024, exact_count_max_bytes=4096)

BLANK_GZIP_WITHIN_WINDOW_CASES = [
    pytest.param(HEAD_ABOVE_BUDGET, 1024, RecordCount.exact(0), id="equals-the-budget"),
    pytest.param(
        HEAD_ABOVE_BUDGET, 1025, RecordCount.exact(0), id="one-byte-over-the-budget"
    ),
    pytest.param(
        HEAD_ABOVE_BUDGET, 5000, RecordCount.exact(0), id="between-budget-and-head"
    ),
    pytest.param(HEAD_ABOVE_BUDGET, 8192, RecordCount.exact(0), id="equals-the-head"),
    pytest.param(
        BUDGET_ABOVE_HEAD, 3000, RecordCount.exact(0), id="between-head-and-budget"
    ),
    pytest.param(
        BUDGET_ABOVE_HEAD, 4096, RecordCount.exact(0), id="equals-the-budget-above-head"
    ),
]

BLANK_PLAIN_WITHIN_WINDOW_CASES = [
    pytest.param(HEAD_ABOVE_BUDGET, 1024, id="equals-the-budget"),
    pytest.param(HEAD_ABOVE_BUDGET, 1025, id="one-byte-over-the-budget"),
    pytest.param(HEAD_ABOVE_BUDGET, 5000, id="between-budget-and-head"),
    pytest.param(HEAD_ABOVE_BUDGET, 8192, id="equals-the-head"),
    pytest.param(BUDGET_ABOVE_HEAD, 3000, id="between-head-and-budget"),
    pytest.param(BUDGET_ABOVE_HEAD, 4096, id="equals-the-budget-above-head"),
]

BLANK_BEYOND_WINDOW_CASES = [
    pytest.param(HEAD_ABOVE_BUDGET, 8193, id="one-byte-beyond-the-head"),
    pytest.param(BUDGET_ABOVE_HEAD, 4097, id="one-byte-beyond-the-budget"),
    pytest.param(BUDGET_ABOVE_HEAD, 10_000, id="far-beyond-the-budget"),
]

NULL_ONLY_LINE = b'{"note": null}\n'

WITHOUT_TYPE_EVIDENCE_OBJECTS = [
    pytest.param(['{"note": null}'], id="null-only-key"),
    pytest.param(['{"a": null}', "{}"], id="null-only-key-then-empty-object"),
    pytest.param(['{"a": null}', '{"b": null}', '{"c": []}'], id="several-keys"),
    pytest.param(
        ['{"m": {"a": null}}', '{"xs": [{}]}', '{"g": [[]]}', '{"t": [null]}'],
        id="empty-containers",
    ),
    pytest.param(
        ['{"a": null, "m": {"b": null}, "t": []}'], id="every-key-on-one-line"
    ),
]

GENERATION_CHANGE_CASES = [
    pytest.param(PLAIN, jsonl(ITEM), id="plain-whole-object"),
    pytest.param(PLAIN, jsonl(*[ITEM] * 5), id="plain-head"),
    pytest.param(GZIPPED, gzipped(jsonl(ITEM)), id="gzip-whole-object"),
    pytest.param(GZIPPED, stored_gzip(jsonl(*[ITEM] * 5)), id="gzip-head"),
]

CORRUPT_GZIP_CASES = [
    pytest.param(jsonl(ITEM), id="plain-text-whole-object"),
    pytest.param(jsonl(*[ITEM] * 5), id="plain-text-large-object"),
    pytest.param(GZIP_HEADER + b"\xff" * 30, id="invalid-deflate-whole-object"),
    pytest.param(GZIP_HEADER + b"\xff" * 300, id="invalid-deflate-large-object"),
    pytest.param(gzipped(jsonl(ITEM)) + b"garbage", id="trailing-garbage-after-member"),
    pytest.param(gzipped(jsonl(ITEM))[:-5], id="truncated-whole-object"),
    pytest.param(
        gzipped(jsonl(ITEM)) + gzipped(jsonl(ITEM))[:-5], id="truncated-second-member"
    ),
    pytest.param(gzipped(jsonl(ITEM))[:-8] + bytes(8), id="checksum-mismatch"),
]

MODERATE_NESTING_CASES = [
    pytest.param(
        nested_arrays,
        "array<" * MODERATE_DEPTH + "bigint" + ">" * MODERATE_DEPTH,
        id="arrays",
    ),
    pytest.param(
        nested_objects,
        "struct<a:" * MODERATE_DEPTH + "bigint" + ">" * MODERATE_DEPTH,
        id="objects",
    ),
]

NESTING_KINDS = [
    pytest.param(nested_arrays, id="arrays"),
    pytest.param(nested_objects, id="objects"),
]

NESTING_SWEEP_DEPTHS = [100, 200, 300, 400, 500, 700, 1000, 1500, 3000, 12_000]

INVALID_LINE_BEYOND_WINDOW_CASES = [
    pytest.param(PLAIN, TWENTY_BYTE_LINE * 5 + b"[1]\n", id="plain"),
    pytest.param(GZIPPED, gzipped(TWENTY_BYTE_LINE * 5 + b"[1]\n"), id="gzip"),
]

INVALID_UTF8_BEYOND_WINDOW_CASES = [
    pytest.param(PLAIN, TWENTY_BYTE_LINE * 5 + b'{"name": "\xff"}\n', id="plain"),
    pytest.param(
        GZIPPED, gzipped(TWENTY_BYTE_LINE * 5 + b'{"name": "\xff"}\n'), id="gzip"
    ),
]

WRONG_DOCUMENT_LAYOUT_CASES = [
    pytest.param(b'{\n  "item_id": 1\n}\n', id="pretty-printed-object"),
    pytest.param(b'[\n  {"item_id": 1}\n]\n', id="multi-line-array-of-objects"),
    pytest.param(
        b'[{"item_id": 1}, {"item_id": 2}]\n', id="single-line-array-of-objects"
    ),
]

LINE_NUMBER_CASES = [
    pytest.param(
        b'{"item_id": 1}\r\n\r\n  \r\n\r\nnot json\r\n',
        5,
        id="carriage-return-line-feed-blank-lines",
    ),
    pytest.param(
        b'{"item_id": 1}\n\r\n\r\nnot json\n', 4, id="lone-carriage-return-lines"
    ),
    pytest.param(
        b'\n\n{"item_id": 1}\r\n\r\nnot json',
        5,
        id="leading-blank-lines-and-no-final-line-break",
    ),
]

EMPTY_GZIP_MEMBER_CASES = [
    pytest.param(gzipped(b"") + gzipped(jsonl(ITEM)), id="empty-member-first"),
    pytest.param(gzipped(jsonl(ITEM)) + gzipped(b""), id="empty-member-last"),
    pytest.param(
        gzipped(jsonl(ITEM)) + gzipped(b"") + gzipped(b""), id="empty-members-last"
    ),
]

GZIP_BUDGET_BOUNDARY_CASES = [
    pytest.param(
        TWENTY_BYTE_LINE * 8 + b'{"item_id": 123}\n',
        RangeRead(0, 200),
        RecordCount.exact(9),
        id="compressed-size-equals-the-exact-budget",
    ),
    pytest.param(
        TWENTY_BYTE_LINE * 8 + b'{"item_id": 1234}\n',
        RangeRead(0, 100),
        RecordCount.unknown(),
        id="compressed-size-one-byte-over-the-exact-budget",
    ),
]

DEPTH_LIMIT_CASES = [
    pytest.param(nested_arrays, nested_array_type(NESTING_BELOW_ROOT), id="arrays"),
    pytest.param(nested_objects, nested_struct_type(NESTING_BELOW_ROOT), id="objects"),
]

BRACKETS_WITHIN_STRINGS_CASES = [
    pytest.param(
        '{"v": "' + "[" * BRACKET_FLOOD + '"}',
        [("v", "string")],
        id="opening-square-brackets",
    ),
    pytest.param(
        '{"v": "' + "{" * BRACKET_FLOOD + '"}',
        [("v", "string")],
        id="opening-braces",
    ),
    pytest.param(
        '{"v": "a\\"' + "[" * BRACKET_FLOOD + '"}',
        [("v", "string")],
        id="after-an-escaped-quote",
    ),
    pytest.param(
        '{"v": "a\\\\", "w": "' + "[" * BRACKET_FLOOD + '"}',
        [("v", "string"), ("w", "string")],
        id="after-an-escaped-backslash-that-ends-a-string",
    ),
    pytest.param(
        '{"s": "[[[", "v": ' + nested_arrays(NESTING_BELOW_ROOT) + "}",
        [("s", "string"), ("v", nested_array_type(NESTING_BELOW_ROOT))],
        id="beside-a-structure-at-the-depth-limit",
    ),
]

ADVERSARIAL_LINE_CASES = [
    pytest.param(
        jsonl(unterminated_string_of_escaped_quotes()),
        WHOLE_OBJECT_ADVERSARIAL_LIMITS,
        RangeRead(0, len(unterminated_string_of_escaped_quotes()) + 1),
        id="whole-object-read",
    ),
    pytest.param(
        jsonl(unterminated_string_of_escaped_quotes()) + TWENTY_BYTE_LINE * 5000,
        HEAD_ADVERSARIAL_LIMITS,
        RangeRead(0, HEAD_ADVERSARIAL_LIMITS.text_head_bytes),
        id="head-read",
    ),
]

LINE_SEPARATORS = ["\n", "\r\n", "\n\n", "\r\n\r\n", "\n  \n", "\r\n\t\r\n", "\n\r\n"]
LEADING_BLANK_LINES = ["", "\n", "\r\n", "  \n", "\r\n\r\n"]

JSON_VALUE_STRATEGY: st.SearchStrategy[JsonValue] = st.one_of(
    st.none(),
    st.text(max_size=3),
    st.booleans(),
    st.integers(min_value=-(2**70), max_value=2**70),
    st.sampled_from([2**63 - 1, 2**63, -(2**63), -(2**63) - 1]),
    st.floats(),
)

JSON_SCALAR_STRATEGIES: dict[str, st.SearchStrategy[JsonScalar]] = {
    "string": st.text(max_size=5),
    "boolean": st.booleans(),
    "bigint": st.integers(min_value=-1000, max_value=1000),
    "double": st.floats(min_value=-1000, max_value=1000, allow_nan=False),
}

WITHOUT_TYPE_EVIDENCE = [
    "null",
    "[]",
    "[null]",
    "[[]]",
    "[{}]",
    "{}",
    '{"x": null}',
    '{"x": []}',
    '{"x": {"y": null}}',
]
STRUCT_KEY_POOL = ["a", "A", "b", "B", "\u212a", "k", "x-y", "unused_key"]
MAX_UNTYPED_INSERTIONS = 2
MAX_PAIRED_DEPTH = 3


@st.composite
def record_of(draw: st.DrawFn, key_types: dict[str, str]) -> FlatRecord:
    keys = draw(st.lists(st.sampled_from(sorted(key_types)), min_size=1, unique=True))

    return {key: draw(JSON_SCALAR_STRATEGIES[key_types[key]]) for key in keys}


@st.composite
def flat_records(draw: st.DrawFn) -> tuple[list[FlatRecord], dict[str, str]]:
    key_types = draw(
        st.dictionaries(
            st.sampled_from("abcde"),
            st.sampled_from(sorted(JSON_SCALAR_STRATEGIES)),
            min_size=1,
        )
    )
    records = draw(st.lists(record_of(key_types), min_size=1, max_size=6))

    return records, key_types


def scalar_type_of(value: JsonScalar) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "bigint" if -(2**63) <= value < 2**63 else "double"
    if isinstance(value, float):
        return "double"

    return "string"


def widest_type_of(kinds: set[str]) -> str:
    if len(kinds) == 1:
        return next(iter(kinds))
    if kinds == {"bigint", "double"}:
        return "double"

    return "string"


def observed_schema_of(values: list[JsonValue]) -> Schema:
    kinds = {scalar_type_of(value) for value in values if value is not None}
    if not kinds:
        return Schema(())

    return schema_of(("v", widest_type_of(kinds)))


def with_inserted(items: list[str], insertions: list[tuple[str, int]]) -> list[str]:
    extended = list(items)
    for text, position in insertions:
        extended.insert(position, text)

    return extended


def entry_text(key: str, value_text: str) -> str:
    return f"{json.dumps(key)}: {value_text}"


def paired_scalar(value: JsonValue) -> PairedText:
    text = json.dumps(value)

    return text, text


def paired_values(depth: int) -> st.SearchStrategy[PairedText]:
    scalars = JSON_VALUE_STRATEGY.map(paired_scalar)
    if depth == 0:
        return scalars

    return st.one_of(scalars, paired_arrays(depth), paired_structs(depth))


@st.composite
def paired_arrays(draw: st.DrawFn, depth: int) -> PairedText:
    elements = draw(st.lists(paired_values(depth - 1), max_size=3))
    insertions = draw(
        st.lists(
            st.tuples(
                st.sampled_from(WITHOUT_TYPE_EVIDENCE),
                st.integers(min_value=0, max_value=3),
            ),
            max_size=MAX_UNTYPED_INSERTIONS,
        )
    )
    original_texts = [original for original, _ in elements]
    extended_texts = with_inserted([extended for _, extended in elements], insertions)

    return "[" + ", ".join(original_texts) + "]", "[" + ", ".join(extended_texts) + "]"


@st.composite
def paired_structs(draw: st.DrawFn, depth: int) -> PairedText:
    key_pool = draw(st.permutations(STRUCT_KEY_POOL))
    typed_count = draw(st.integers(min_value=0, max_value=3))
    typed_keys = key_pool[:typed_count]
    untyped_keys = draw(
        st.lists(st.sampled_from(STRUCT_KEY_POOL), max_size=MAX_UNTYPED_INSERTIONS)
    )
    typed_values = [draw(paired_values(depth - 1)) for _ in typed_keys]
    untyped_entries = [
        (
            entry_text(key, draw(st.sampled_from(WITHOUT_TYPE_EVIDENCE))),
            draw(st.integers(min_value=0, max_value=3)),
        )
        for key in untyped_keys
    ]
    original_entries = [
        entry_text(key, original)
        for key, (original, _) in zip(typed_keys, typed_values, strict=True)
    ]
    extended_entries = with_inserted(
        [
            entry_text(key, extended)
            for key, (_, extended) in zip(typed_keys, typed_values, strict=True)
        ],
        untyped_entries,
    )

    return "{" + ", ".join(original_entries) + "}", "{" + ", ".join(
        extended_entries
    ) + "}"


def outcome_of(lines: list[str]) -> InspectionResult | str:
    try:
        return inspect_bytes(jsonl(*lines), limits=ROOMY)
    except InspectionError as error:
        return str(error)


def laid_out_records(
    record_count: int,
    separators: list[str],
    leading_blank_lines: str,
    ends_with_separator: bool,
) -> bytes:
    records = [f'{{"a": {index}}}' for index in range(record_count)]
    body = "".join(
        record + separator
        for record, separator in zip(records, separators, strict=False)
    )
    if ends_with_separator:
        return (leading_blank_lines + body).encode()

    return (
        leading_blank_lines + body.removesuffix(separators[record_count - 1])
    ).encode()


class TestEmptyObject:
    @pytest.mark.parametrize("file_format", [PLAIN, GZIPPED], ids=["plain", "gzip"])
    def test_reads_nothing_and_counts_zero_records(
        self, file_format: JsonFormat
    ) -> None:
        source = source_of(b"")

        result = inspect_source(source, file_format)

        assert source.reads == ()
        assert result == InspectionResult(Schema(()), RecordCount.exact(0))


class TestBlankOnlyObject:
    @pytest.mark.parametrize(("file_format", "content"), BLANK_ONLY_CASES)
    def test_counts_zero_records_with_an_empty_schema_when_the_whole_object_is_blank(
        self, file_format: JsonFormat, content: bytes
    ) -> None:
        source = source_of(content)

        result = inspect_source(source, file_format)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(Schema(()), RecordCount.exact(0))


class TestBlankOnlyWindow:
    @pytest.mark.parametrize(
        ("limits", "length", "expected_count"), BLANK_GZIP_WITHIN_WINDOW_CASES
    )
    def test_counts_blank_only_gzip_text_exactly_only_while_it_fits_the_exact_budget(
        self, limits: InspectionLimits, length: int, expected_count: RecordCount
    ) -> None:
        source = source_of(blank_object(GZIPPED, length))

        result = inspect_source(source, GZIPPED, limits)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(Schema(()), expected_count)

    @pytest.mark.parametrize(("limits", "length"), BLANK_PLAIN_WITHIN_WINDOW_CASES)
    def test_counts_blank_only_plain_text_exactly_whenever_the_object_fits_the_window(
        self, limits: InspectionLimits, length: int
    ) -> None:
        source = source_of(blank_object(PLAIN, length))

        result = inspect_source(source, PLAIN, limits)

        assert source.reads == (RangeRead(0, length),)
        assert result == InspectionResult(Schema(()), RecordCount.exact(0))

    @pytest.mark.parametrize("file_format", [PLAIN, GZIPPED], ids=["plain", "gzip"])
    @pytest.mark.parametrize(("limits", "length"), BLANK_BEYOND_WINDOW_CASES)
    def test_rejects_blank_only_text_extending_beyond_the_window(
        self, file_format: JsonFormat, limits: InspectionLimits, length: int
    ) -> None:
        data = blank_object(file_format, length)

        with pytest.raises(InspectionError, match="no complete record"):
            inspect_bytes(data, file_format, limits)


class TestReadBudget:
    @pytest.mark.parametrize("line_count", [1, 6, 10])
    def test_reads_the_whole_object_once_when_it_fits_the_exact_count_budget(
        self, line_count: int
    ) -> None:
        source = source_of(TWENTY_BYTE_LINE * line_count)

        inspect_source(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert source.bytes_read == source.size

    def test_reads_only_the_head_one_byte_beyond_the_exact_count_budget(self) -> None:
        source = source_of(TWENTY_BYTE_LINE * 10 + b"\n")

        inspect_source(source)

        assert source.size == 201
        assert source.reads == (RangeRead(0, 100),)

    def test_reads_only_the_head_of_a_large_object(self) -> None:
        source = source_of(TWENTY_BYTE_LINE * 1000)

        inspect_source(source)

        assert source.reads == (RangeRead(0, 100),)
        assert source.bytes_read == 100

    @pytest.mark.parametrize("line_count", [12, 15])
    def test_reads_the_whole_object_when_the_head_covers_it_beyond_the_exact_budget(
        self, line_count: int
    ) -> None:
        source = source_of(TWENTY_BYTE_LINE * line_count)

        result = inspect_source(source, limits=WIDE_HEAD)

        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == RecordCount.exact(line_count)

    def test_reads_only_the_head_when_the_object_exceeds_both_budgets(self) -> None:
        source = source_of(TWENTY_BYTE_LINE * 16)

        result = inspect_source(source, limits=WIDE_HEAD)

        assert source.reads == (RangeRead(0, 300),)
        assert result.record_count == RecordCount.estimated(16)


class TestExactCounts:
    def test_counts_every_line_of_an_object_within_the_exact_count_budget(
        self,
    ) -> None:
        result = inspect_bytes(TWENTY_BYTE_LINE * 10)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(10))

    def test_counts_a_final_line_without_a_line_break(self) -> None:
        result = inspect_bytes(b'{"item_id": 1}\n{"source": "web"}')

        assert result == InspectionResult(
            schema_of(("item_id", "bigint"), ("source", "string")),
            RecordCount.exact(2),
        )

    def test_counts_a_final_line_without_a_line_break_beyond_the_inference_window(
        self,
    ) -> None:
        result = inspect_bytes(TWENTY_BYTE_LINE * 6 + TWENTY_BYTE_LINE[:-1])

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(7))

    def test_skips_blank_and_whitespace_only_lines(self) -> None:
        result = inspect_bytes(b'\n  \n{"a": 1}\n\t\n\n{"a": 2}\n   \n')

        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.exact(2)
        )

    def test_reads_records_terminated_by_carriage_return_line_feed(self) -> None:
        result = inspect_bytes(b'{"a": 1}\r\n\r\n{"a": 2}\r\n{"b": "x"}\r\n')

        assert result == InspectionResult(
            schema_of(("a", "bigint"), ("b", "string")), RecordCount.exact(3)
        )

    def test_drops_a_leading_byte_order_mark(self) -> None:
        result = inspect_bytes(BYTE_ORDER_MARK + jsonl('{"a": 1}', '{"a": 2}'))

        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.exact(2)
        )

    @pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
    def test_splits_records_only_on_line_breaks_not_on_unicode_separators(
        self, separator: str
    ) -> None:
        result = inspect_bytes(jsonl('{"note": "a' + separator + 'b"}'))

        assert result == InspectionResult(
            schema_of(("note", "string")), RecordCount.exact(1)
        )

    @given(st.integers(min_value=1, max_value=10))
    def test_counts_any_number_of_uniform_lines_within_the_budget(
        self, line_count: int
    ) -> None:
        result = inspect_bytes(TWENTY_BYTE_LINE * line_count)

        assert result.record_count == RecordCount.exact(line_count)


class TestEstimatedCounts:
    def test_scales_the_complete_head_lines_to_the_object_size(self) -> None:
        result = inspect_bytes(TWENTY_BYTE_LINE * 1000)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(1000))

    def test_ignores_the_bytes_after_the_last_complete_line_of_the_head(self) -> None:
        limits = InspectionLimits(text_head_bytes=110, exact_count_max_bytes=200)

        result = inspect_bytes(TWENTY_BYTE_LINE * 1000, limits=limits)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(1000))

    def test_measures_carriage_return_line_feed_lines_with_their_line_breaks(
        self,
    ) -> None:
        result = inspect_bytes(TWENTY_BYTE_CRLF_LINE * 1000)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(1000))

    @pytest.mark.parametrize(
        ("tail_line", "expected_count"),
        [(b'{"item_id":1}\n', 13), (b'{"a":1}\n', 12)],
        ids=["254-bytes-is-12.7-records", "248-bytes-is-12.4-records"],
    )
    def test_rounds_the_estimate_to_the_nearest_whole_record(
        self, tail_line: bytes, expected_count: int
    ) -> None:
        result = inspect_bytes(TWENTY_BYTE_LINE * 12 + tail_line)

        assert result.record_count == RecordCount.estimated(expected_count)

    def test_counts_blank_lines_as_bytes_but_not_as_records(self) -> None:
        data = TWENTY_BYTE_LINE * 4 + b"\n" + b"  \n" + TWENTY_BYTE_LINE * 45

        result = inspect_bytes(data)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(47))

    def test_ignores_a_multibyte_character_cut_by_the_head_boundary(self) -> None:
        cut_line = '{"name": "aaaaaaaaaé"}\n'.encode()
        data = TWENTY_BYTE_LINE * 4 + cut_line + TWENTY_BYTE_LINE * 48

        result = inspect_bytes(data)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(53))

    def test_ignores_a_final_head_line_that_is_valid_json_but_not_terminated(
        self,
    ) -> None:
        unterminated_line = b'{"extra": 1}' + b" " * 28 + b"\n"
        data = TWENTY_BYTE_LINE * 3 + unterminated_line + TWENTY_BYTE_LINE * 10

        result = inspect_bytes(data)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(15))

    def test_infers_the_schema_from_the_complete_head_lines_only(self) -> None:
        head_lines = jsonl(
            '{"item_id": 1, "source": "web"}',
            '{"item_id": 2, "contact": {"Email": "a"}}',
            '{"phone": "555"}',
        )
        data = head_lines + b'{"extra": 1, "more": 2}\n' + TWENTY_BYTE_LINE * 10

        result = inspect_bytes(data)

        assert result == InspectionResult(
            schema_of(
                ("item_id", "bigint"),
                ("source", "string"),
                ("contact", "struct<Email:string>"),
                ("phone", "string"),
            ),
            RecordCount.estimated(10),
        )

    @given(st.integers(min_value=11, max_value=500))
    def test_estimates_any_number_of_uniform_lines_beyond_the_budget(
        self, line_count: int
    ) -> None:
        result = inspect_bytes(TWENTY_BYTE_LINE * line_count)

        assert result.record_count == RecordCount.estimated(line_count)


class TestInferenceWindow:
    def test_infers_from_the_head_even_when_the_whole_object_was_read(self) -> None:
        data = TWENTY_BYTE_LINE * 5 + b'{"extra": 1}\n'

        result = inspect_bytes(data)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(6))

    @pytest.mark.parametrize(
        "line",
        [note_record(99) + "\n", note_record(100)],
        ids=["line-break-is-the-last-head-byte", "record-is-the-whole-object"],
    )
    def test_accepts_a_record_that_exactly_fills_the_head(self, line: str) -> None:
        result = inspect_bytes(line.encode())

        assert result == InspectionResult(
            schema_of(("note", "string")), RecordCount.exact(1)
        )

    @pytest.mark.parametrize("data", NO_COMPLETE_RECORD)
    def test_rejects_an_object_without_a_complete_record_in_the_head(
        self, data: bytes
    ) -> None:
        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data)


class TestInvalidRecords:
    @pytest.mark.parametrize("bad_line", NOT_A_JSON_OBJECT)
    def test_rejects_a_line_that_is_not_a_json_object_naming_its_line_number(
        self, bad_line: str
    ) -> None:
        data = jsonl('{"item_id": 1}', '{"item_id": 2}', bad_line, '{"item_id": 4}')

        with pytest.raises(InspectionError, match=r"line 3\b"):
            inspect_bytes(data)

    def test_numbers_lines_including_blank_ones(self) -> None:
        data = b'{"item_id": 1}\n\n  \nnot json\n'

        with pytest.raises(InspectionError, match=r"line 4\b"):
            inspect_bytes(data)

    def test_numbers_carriage_return_line_feed_as_one_line_break(self) -> None:
        data = b'{"item_id": 1}\r\n{"item_id": 2}\r\n[1]\r\n'

        with pytest.raises(InspectionError, match=r"line 3\b"):
            inspect_bytes(data)

    def test_reports_a_bad_line_found_in_the_head_of_a_large_object(self) -> None:
        data = TWENTY_BYTE_LINE * 2 + b"[1, 2]\n" + TWENTY_BYTE_LINE * 10

        with pytest.raises(InspectionError, match=r"line 3\b"):
            inspect_bytes(data)

    @pytest.mark.parametrize("data", INVALID_UTF8_LINES)
    def test_rejects_invalid_utf8_in_the_parsed_text(self, data: bytes) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(data)

    def test_rejects_invalid_utf8_in_the_head_of_a_large_object(self) -> None:
        data = b'{"name": "\xff"}\n' + TWENTY_BYTE_LINE * 12

        with pytest.raises(InspectionError):
            inspect_bytes(data)


class TestScalarInference:
    @pytest.mark.parametrize(("lines", "columns"), SCALAR_CASES)
    def test_infers_the_column_types(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)


class TestArrayInference:
    @pytest.mark.parametrize(("lines", "columns"), ARRAY_CASES)
    def test_infers_the_element_type_by_merging_every_element(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)


class TestStructInference:
    @pytest.mark.parametrize(("lines", "columns"), STRUCT_CASES)
    def test_infers_structs_with_verbatim_field_names_merged_across_lines(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)


class TestNullInference:
    @pytest.mark.parametrize(("lines", "columns"), NULL_CASES)
    def test_leaves_out_columns_and_fields_seen_only_without_type_evidence(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)

    @pytest.mark.parametrize(("lines", "columns"), FIRST_TYPED_OCCURRENCE_CASES)
    def test_orders_and_spells_keys_by_first_typed_occurrence(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)


class TestConflictInference:
    @pytest.mark.parametrize(("first_value", "second_value"), CONFLICT_CASES)
    def test_falls_back_to_string_when_two_values_cannot_be_merged(
        self, first_value: str, second_value: str
    ) -> None:
        schema = infer(record_with(first_value), record_with(second_value))

        assert schema == schema_of(("v", "string"))

    @pytest.mark.parametrize(("lines", "columns"), NESTED_CONFLICT_CASES)
    def test_keeps_conflicts_local_to_the_element_or_field_that_clashes(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)


class TestUntypedContainerInference:
    @BOTH_ORDERS
    @pytest.mark.parametrize("lines", UNTYPED_CONTAINER_CASES)
    def test_creates_no_column_from_untyped_containers_of_different_shapes(
        self, lines: list[str], is_reversed: bool
    ) -> None:
        data = jsonl(*ordered(lines, is_reversed))

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult.empty(RecordCount.exact(len(lines)))

    @BOTH_ORDERS
    @pytest.mark.parametrize(("lines", "columns"), TYPED_BESIDE_UNTYPED_CONTAINER_CASES)
    def test_types_a_column_only_from_the_values_that_carry_type_evidence(
        self, lines: list[str], columns: list[tuple[str, str]], is_reversed: bool
    ) -> None:
        schema = infer(*ordered(lines, is_reversed))

        assert schema == schema_of(*columns)

    @BOTH_ORDERS
    @pytest.mark.parametrize(("lines", "columns"), TYPED_CONTAINER_CONFLICT_CASES)
    def test_still_falls_back_to_string_when_typed_containers_clash(
        self, lines: list[str], columns: list[tuple[str, str]], is_reversed: bool
    ) -> None:
        schema = infer(*ordered(lines, is_reversed))

        assert schema == schema_of(*columns)

    @BOTH_ORDERS
    @pytest.mark.parametrize(
        ("untyped_value", "scalar_value", "hive_type"), UNTYPED_BESIDE_SCALAR_CASES
    )
    def test_types_the_column_from_a_scalar_beside_a_value_without_type_evidence(
        self,
        untyped_value: str,
        scalar_value: str,
        hive_type: str,
        is_reversed: bool,
    ) -> None:
        lines = ordered(
            [record_with(untyped_value), record_with(scalar_value)], is_reversed
        )

        assert infer(*lines) == schema_of(("v", hive_type))

    @pytest.mark.parametrize(("values", "hive_type"), UNTYPED_AND_SCALAR_MIX_CASES)
    def test_types_the_column_from_the_scalar_in_every_order_of_several_values(
        self, values: list[str], hive_type: str
    ) -> None:
        lines = [record_with(value) for value in values]

        assert infer(*lines) == schema_of(("v", hive_type))

    @BOTH_ORDERS
    @pytest.mark.parametrize(("lines", "columns"), SCALAR_BESIDE_NESTED_UNTYPED_CASES)
    def test_types_a_nested_slot_from_a_scalar_beside_a_value_without_type_evidence(
        self, lines: list[str], columns: list[tuple[str, str]], is_reversed: bool
    ) -> None:
        schema = infer(*ordered(lines, is_reversed))

        assert schema == schema_of(*columns)

    @pytest.mark.parametrize("values", TYPED_CLASH_MIX_CASES)
    def test_still_falls_back_to_string_when_typed_values_clash_beside_untyped_ones(
        self, values: list[str]
    ) -> None:
        lines = [record_with(value) for value in values]

        assert infer(*lines) == schema_of(("v", "string"))


class TestColumnNaming:
    @pytest.mark.parametrize(("lines", "columns"), COLUMN_CASES)
    def test_orders_lowercases_and_merges_top_level_columns(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)

    @pytest.mark.parametrize(
        "blank_key",
        [
            pytest.param("", id="empty"),
            pytest.param(" ", id="space"),
            pytest.param("   ", id="spaces"),
        ],
    )
    def test_rejects_a_blank_top_level_key(self, blank_key: str) -> None:
        data = jsonl(json.dumps({"item_id": 1, blank_key: 2}))

        with pytest.raises(InspectionError):
            inspect_bytes(data, limits=ROOMY)

    @pytest.mark.parametrize("field_name", UNREPRESENTABLE_FIELD_NAMES)
    def test_rejects_nested_field_names_hive_cannot_represent_naming_the_column(
        self, field_name: str
    ) -> None:
        data = jsonl(json.dumps({"item_id": 1, "contact": {field_name: 1}}))

        with pytest.raises(InspectionError, match="contact"):
            inspect_bytes(data, limits=ROOMY)

    def test_rejects_unrepresentable_field_names_inside_arrays(self) -> None:
        data = jsonl('{"items": [{"x-y": 1}]}')

        with pytest.raises(InspectionError, match="items"):
            inspect_bytes(data, limits=ROOMY)

    def test_rejects_unrepresentable_field_names_at_any_depth(self) -> None:
        data = jsonl('{"outer": {"inner": {"x y": 1}}}')

        with pytest.raises(InspectionError, match="outer"):
            inspect_bytes(data, limits=ROOMY)

    def test_rejects_an_unrepresentable_field_name_seen_only_on_a_later_line(
        self,
    ) -> None:
        data = jsonl('{"contact": {"Email": "a"}}', '{"contact": {"x-y": 1}}')

        with pytest.raises(InspectionError, match="contact"):
            inspect_bytes(data, limits=ROOMY)


class TestGzipObjects:
    def test_reads_a_small_object_whole_and_counts_it_exactly(self) -> None:
        source = source_of(gzipped(jsonl('{"item_id": 1}', '{"source": "web"}')))

        result = inspect_source(source, GZIPPED)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            schema_of(("item_id", "bigint"), ("source", "string")),
            RecordCount.exact(2),
        )

    def test_decompresses_every_member_of_a_multi_member_stream(self) -> None:
        first_member = gzipped(jsonl('{"item_id": 1}', '{"item_id": 2}'))
        second_member = gzipped(jsonl('{"source": "web"}'))

        result = inspect_bytes(first_member + second_member, GZIPPED)

        assert result == InspectionResult(
            schema_of(("item_id", "bigint"), ("source", "string")),
            RecordCount.exact(3),
        )

    def test_counts_a_final_line_without_a_line_break(self) -> None:
        result = inspect_bytes(gzipped(b'{"item_id": 1}\n{"source": "web"}'), GZIPPED)

        assert result == InspectionResult(
            schema_of(("item_id", "bigint"), ("source", "string")),
            RecordCount.exact(2),
        )

    def test_drops_a_leading_byte_order_mark_after_decompressing(self) -> None:
        result = inspect_bytes(gzipped(BYTE_ORDER_MARK + jsonl('{"a": 1}')), GZIPPED)

        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.exact(1)
        )

    def test_infers_from_the_head_of_the_decompressed_text_only(self) -> None:
        data = TWENTY_BYTE_LINE * 5 + b'{"extra": 1}\n'

        result = inspect_bytes(gzipped(data), GZIPPED)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(6))

    @pytest.mark.parametrize(
        ("content", "expected_count"),
        [
            pytest.param(
                TWENTY_BYTE_LINE * 10,
                RecordCount.exact(10),
                id="decompressed-size-equals-the-budget",
            ),
            pytest.param(
                TWENTY_BYTE_LINE * 10 + b"\n",
                RecordCount.unknown(),
                id="decompressed-size-one-byte-over-the-budget",
            ),
            pytest.param(
                TWENTY_BYTE_LINE * 50,
                RecordCount.unknown(),
                id="decompressed-size-far-over-the-budget",
            ),
        ],
    )
    def test_counts_exactly_only_while_the_decompressed_text_fits_the_budget(
        self, content: bytes, expected_count: RecordCount
    ) -> None:
        source = source_of(gzipped(content))

        result = inspect_source(source, GZIPPED)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, expected_count)

    def test_reads_only_the_compressed_head_when_the_object_exceeds_the_budget(
        self,
    ) -> None:
        source = source_of(stored_gzip(TWENTY_BYTE_LINE * 15))

        result = inspect_source(source, GZIPPED)

        assert source.size > SMALL.exact_count_max_bytes
        assert source.reads == (RangeRead(0, 100),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    def test_ignores_a_final_line_cut_off_by_the_compressed_head(self) -> None:
        unterminated_line = b'{"extra": 1}' + b" " * 13 + b"\n"
        data = TWENTY_BYTE_LINE * 3 + unterminated_line + TWENTY_BYTE_LINE * 10

        result = inspect_bytes(stored_gzip(data), GZIPPED)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    def test_counts_exactly_when_the_head_covers_a_compressed_object_beyond_the_budget(
        self,
    ) -> None:
        source = source_of(stored_gzip(TWENTY_BYTE_LINE * 9 + b'{"a": 12}\n'))

        result = inspect_source(source, GZIPPED, WIDE_HEAD)

        assert source.size > WIDE_HEAD.exact_count_max_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            schema_of(("item_id", "bigint"), ("a", "bigint")), RecordCount.exact(10)
        )

    def test_numbers_lines_of_the_decompressed_text(self) -> None:
        data = gzipped(jsonl('{"item_id": 1}', '{"item_id": 2}', "[1]"))

        with pytest.raises(InspectionError, match=r"line 3\b"):
            inspect_bytes(data, GZIPPED)

    def test_rejects_invalid_utf8_in_the_decompressed_text(self) -> None:
        data = gzipped(b'{"name": "\xff"}\n')

        with pytest.raises(InspectionError):
            inspect_bytes(data, GZIPPED)

    def test_rejects_a_decompressed_text_without_a_complete_record_in_the_head(
        self,
    ) -> None:
        data = gzipped(note_record(140).encode() + b"\n")

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data, GZIPPED)

    def test_rejects_a_decompressed_text_whose_head_holds_only_blank_lines(
        self,
    ) -> None:
        data = gzipped(b"\n" * 120 + TWENTY_BYTE_LINE)

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data, GZIPPED)

    @pytest.mark.parametrize("data", CORRUPT_GZIP_CASES)
    def test_rejects_data_that_is_not_a_valid_gzip_stream(self, data: bytes) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(data, GZIPPED)


class TestGzipBomb:
    def test_stops_decompressing_once_the_exact_budget_is_exceeded(self) -> None:
        bomb = gzip.compress(
            b'{"item_id": 1}\n' + b" " * BOMB_DECOMPRESSED_BYTES,
            compresslevel=1,
            mtime=0,
        )
        source = source_of(bomb)

        result, peak_bytes = inspect_tracing_memory(source, GZIPPED, BOMB_LIMITS)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())
        assert peak_bytes < BOMB_MEMORY_BUDGET_BYTES


class TestGenerationChange:
    @pytest.mark.parametrize(("file_format", "content"), GENERATION_CHANGE_CASES)
    def test_lets_the_generation_change_propagate_unchanged(
        self, file_format: JsonFormat, content: bytes
    ) -> None:
        source = source_of(content)
        source.overwrite(jsonl(ITEM), REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            inspect_source(source, file_format)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == FIRST_GENERATION


class TestFlatRecordProperties:
    @given(flat_records())
    def test_infers_the_union_of_keys_in_first_seen_order_with_their_value_types(
        self, case: tuple[list[FlatRecord], dict[str, str]]
    ) -> None:
        records, key_types = case
        data = jsonl(*(json.dumps(record) for record in records))
        first_seen_keys = list(
            dict.fromkeys(key for record in records for key in record)
        )

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult(
            schema_of(*((key, key_types[key]) for key in first_seen_keys)),
            RecordCount.exact(len(records)),
        )

    @given(st.lists(JSON_VALUE_STRATEGY, min_size=1, max_size=6))
    def test_widens_each_column_to_the_narrowest_type_covering_every_value_seen(
        self, values: list[JsonValue]
    ) -> None:
        data = jsonl(*(json.dumps({"v": value}) for value in values))

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult(
            observed_schema_of(values), RecordCount.exact(len(values))
        )

    @example([('{"b": 1}', '{"a": null, "b": 1}'), ('{"a": 1}', '{"a": 1}')])
    @example([('{"x": 1}', '{"x": 1, "x": []}')])
    @example([('{"x": 1, "y": 2}', '{"y": [], "x": 1, "y": 2}')])
    @example([('{"a": {"x": 1}}', '{"a": {"x": 1, "x": null}}')])
    @example([('{"a": [{"B": 1}]}', '{"a": [{"b": null, "B": 1, "B": []}]}')])
    @settings(max_examples=150)
    @given(st.lists(paired_structs(MAX_PAIRED_DEPTH), min_size=1, max_size=4))
    def test_never_changes_the_outcome_when_untyped_values_are_inserted_anywhere(
        self, line_pairs: list[PairedText]
    ) -> None:
        original_lines = [original for original, _ in line_pairs]
        extended_lines = [extended for _, extended in line_pairs]

        outcome = outcome_of(extended_lines)

        assert outcome == outcome_of(original_lines)

    @given(st.lists(st.sampled_from(WITHOUT_TYPE_EVIDENCE), min_size=1, max_size=6))
    def test_infers_no_columns_when_no_line_has_type_evidence(
        self, value_texts: list[str]
    ) -> None:
        lines = [
            f'{{"key_{index}": {value_text}}}'
            for index, value_text in enumerate(value_texts)
        ]

        result = inspect_bytes(jsonl(*lines), limits=ROOMY)

        assert result == InspectionResult(Schema(()), RecordCount.exact(len(lines)))

    @given(flat_records(), st.integers(min_value=0, max_value=6))
    def test_infers_the_same_from_gzip_whatever_the_member_boundaries(
        self, case: tuple[list[FlatRecord], dict[str, str]], split_index: int
    ) -> None:
        records, _ = case
        lines = [json.dumps(record) for record in records]
        members = gzipped(jsonl(*lines[:split_index])) + gzipped(
            jsonl(*lines[split_index:])
        )

        result = inspect_bytes(members, GZIPPED, ROOMY)

        assert result == inspect_bytes(jsonl(*lines), limits=ROOMY)


class TestPathologicalNesting:
    @pytest.mark.parametrize(("nesting", "expected_type"), MODERATE_NESTING_CASES)
    def test_infers_moderately_deep_nesting(
        self, nesting: Nesting, expected_type: str
    ) -> None:
        data = jsonl(record_with(nesting(MODERATE_DEPTH)))

        result = inspect_bytes(data, limits=DEEP_LIMITS)

        assert result == InspectionResult(
            schema_of(("v", expected_type)), RecordCount.exact(1)
        )

    def test_leaves_out_moderately_deep_empty_arrays(self) -> None:
        data = jsonl(record_with(nested_empty_arrays(MODERATE_DEPTH)))

        result = inspect_bytes(data, limits=DEEP_LIMITS)

        assert result == InspectionResult(Schema(()), RecordCount.exact(1))

    @pytest.mark.parametrize("nesting", NESTING_KINDS)
    def test_rejects_a_record_nested_far_beyond_any_sane_depth(
        self, nesting: Nesting
    ) -> None:
        source = source_of(jsonl(record_with(nesting(PATHOLOGICAL_DEPTH))))

        outcome = inspection_outcome(source, limits=DEEP_LIMITS)

        assert isinstance(outcome, InspectionError)

    @pytest.mark.parametrize("depth", NESTING_SWEEP_DEPTHS)
    @pytest.mark.parametrize("nesting", NESTING_KINDS)
    def test_never_lets_a_recursion_error_escape_at_any_depth(
        self, nesting: Nesting, depth: int
    ) -> None:
        source = source_of(jsonl(record_with(nesting(depth))))

        outcome = inspection_outcome(source, limits=DEEP_LIMITS)

        assert not isinstance(outcome, RecursionError)

    def test_rejects_pathological_nesting_beyond_the_inference_window(self) -> None:
        source = source_of(TWENTY_BYTE_LINE * 5 + jsonl(pathological_line()))

        outcome = inspection_outcome(source, limits=SHORT_WINDOW_LIMITS)

        assert isinstance(outcome, InspectionError)

    def test_rejects_pathological_nesting_in_the_head_of_a_large_object(self) -> None:
        source = source_of(jsonl(pathological_line()) + TWENTY_BYTE_LINE * 6000)

        outcome = inspection_outcome(source, limits=DEEP_HEAD_LIMITS)

        assert source.reads == (RangeRead(0, DEEP_HEAD_LIMITS.text_head_bytes),)
        assert isinstance(outcome, InspectionError)

    def test_rejects_pathological_nesting_in_decompressed_text(self) -> None:
        source = source_of(gzipped(jsonl(pathological_line())))

        outcome = inspection_outcome(source, GZIPPED, DEEP_LIMITS)

        assert isinstance(outcome, InspectionError)


class TestOversizedIntegers:
    @pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
    def test_infers_an_integer_beyond_the_interpreter_digit_limit_as_double(
        self, sign: str
    ) -> None:
        data = jsonl(record_with(sign + "9" * OVERSIZED_INTEGER_DIGITS))

        result = inspect_bytes(data, limits=DEEP_LIMITS)

        assert result == InspectionResult(
            schema_of(("v", "double")), RecordCount.exact(1)
        )


class TestRecordsBeyondTheInferenceWindow:
    @pytest.mark.parametrize(
        ("file_format", "content"), INVALID_LINE_BEYOND_WINDOW_CASES
    )
    def test_rejects_an_invalid_line_the_whole_object_read_reaches(
        self, file_format: JsonFormat, content: bytes
    ) -> None:
        with pytest.raises(InspectionError, match=r"line 6\b"):
            inspect_bytes(content, file_format)

    @pytest.mark.parametrize(
        ("file_format", "content"), INVALID_UTF8_BEYOND_WINDOW_CASES
    )
    def test_rejects_invalid_utf8_the_whole_object_read_reaches(
        self, file_format: JsonFormat, content: bytes
    ) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(content, file_format)

    def test_never_sees_an_invalid_line_beyond_the_head_of_a_large_object(self) -> None:
        data = TWENTY_BYTE_LINE * 10 + b"not json\n" + TWENTY_BYTE_LINE * 10

        result = inspect_bytes(data)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(20))

    def test_ignores_invalid_utf8_in_the_line_cut_by_the_head_boundary(self) -> None:
        cut_line = b'{"name": "\xff' + b"a" * 26 + b'"}\n'
        data = TWENTY_BYTE_LINE * 4 + cut_line + TWENTY_BYTE_LINE * 10

        result = inspect_bytes(data)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(16))


class TestHeadBoundary:
    def test_estimates_from_a_head_exactly_filled_by_one_complete_line(self) -> None:
        source = source_of((note_record(99) + "\n").encode() * 5)

        result = inspect_source(source)

        assert source.reads == (RangeRead(0, 100),)
        assert result == InspectionResult(
            schema_of(("note", "string")), RecordCount.estimated(5)
        )

    def test_rejects_a_head_ending_one_byte_before_the_first_line_break(self) -> None:
        source = source_of((note_record(100) + "\n").encode() * 5)

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_source(source)


class TestByteOrderMarkInLargeObjects:
    def test_drops_the_mark_from_the_head_of_a_large_object(self) -> None:
        source = source_of(BYTE_ORDER_MARK + TWENTY_BYTE_LINE * 1000)

        result = inspect_source(source)

        assert source.bytes_read == SMALL.text_head_bytes + len(BYTE_ORDER_MARK)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(1000))

    def test_drops_the_mark_from_the_decompressed_head(self) -> None:
        data = stored_gzip(BYTE_ORDER_MARK + TWENTY_BYTE_LINE * 15)

        result = inspect_bytes(data, GZIPPED)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())


class TestRecordsWithoutKeys:
    def test_counts_empty_objects_without_inferring_any_column(self) -> None:
        result = inspect_bytes(jsonl("{}", "{}"))

        assert result == InspectionResult(Schema(()), RecordCount.exact(2))

    def test_counts_empty_objects_beside_keyed_records(self) -> None:
        result = inspect_bytes(jsonl("{}", '{"item_id": 1}', "{}"))

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(3))


class TestRecordsWithoutTypeEvidence:
    @pytest.mark.parametrize("lines", WITHOUT_TYPE_EVIDENCE_OBJECTS)
    def test_counts_every_record_without_inferring_any_column(
        self, lines: list[str]
    ) -> None:
        result = inspect_bytes(jsonl(*lines), limits=ROOMY)

        assert result == InspectionResult(Schema(()), RecordCount.exact(len(lines)))

    def test_counts_records_without_evidence_beside_typed_records(self) -> None:
        data = jsonl('{"a": null}', '{"item_id": 1}', '{"b": []}', "{}")

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(4))

    def test_estimates_the_count_of_a_large_object_from_its_head(self) -> None:
        source = source_of(NULL_ONLY_LINE * 1000)

        result = inspect_source(source)

        assert source.reads == (RangeRead(0, SMALL.text_head_bytes),)
        assert result == InspectionResult(Schema(()), RecordCount.estimated(1000))

    @pytest.mark.parametrize(
        ("line_count", "expected_count"),
        [
            pytest.param(3, RecordCount.exact(3), id="within-the-exact-budget"),
            pytest.param(20, RecordCount.unknown(), id="beyond-the-exact-budget"),
        ],
    )
    def test_counts_a_gzip_object_exactly_only_within_the_exact_budget(
        self, line_count: int, expected_count: RecordCount
    ) -> None:
        source = source_of(gzipped(NULL_ONLY_LINE * line_count))

        result = inspect_source(source, GZIPPED)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(Schema(()), expected_count)


class TestWrongDocumentLayout:
    @pytest.mark.parametrize("data", WRONG_DOCUMENT_LAYOUT_CASES)
    def test_rejects_a_document_that_is_not_one_object_per_line_at_its_first_line(
        self, data: bytes
    ) -> None:
        with pytest.raises(InspectionError, match=r"line 1\b"):
            inspect_bytes(data)


class TestLineLayout:
    @pytest.mark.parametrize(("data", "line_number"), LINE_NUMBER_CASES)
    def test_numbers_physical_lines_whatever_blank_line_breaks_precede_the_bad_one(
        self, data: bytes, line_number: int
    ) -> None:
        with pytest.raises(InspectionError, match=rf"line {line_number}\b"):
            inspect_bytes(data)

    @given(
        st.integers(min_value=1, max_value=6),
        st.lists(st.sampled_from(LINE_SEPARATORS), min_size=6, max_size=6),
        st.sampled_from(LEADING_BLANK_LINES),
        st.booleans(),
    )
    def test_counts_every_record_whatever_blank_lines_and_line_breaks_surround_it(
        self,
        record_count: int,
        separators: list[str],
        leading_blank_lines: str,
        ends_with_separator: bool,
    ) -> None:
        data = laid_out_records(
            record_count, separators, leading_blank_lines, ends_with_separator
        )

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.exact(record_count)
        )


class TestGzipStreamIntegrity:
    @pytest.mark.parametrize("data", EMPTY_GZIP_MEMBER_CASES)
    def test_skips_members_without_content(self, data: bytes) -> None:
        result = inspect_bytes(data, GZIPPED)

        assert result == InspectionResult(
            schema_of(
                ("item_id", "bigint"),
                ("source", "string"),
                ("contact", "struct<Email:string>"),
            ),
            RecordCount.exact(1),
        )

    def test_rejects_blank_decompressed_text_beyond_the_exact_budget(self) -> None:
        data = gzipped(b"\n" * 300)

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data, GZIPPED)

    @pytest.mark.parametrize(
        ("content", "expected_read", "expected_count"), GZIP_BUDGET_BOUNDARY_CASES
    )
    def test_reads_the_whole_object_only_while_the_compressed_size_fits_the_budget(
        self, content: bytes, expected_read: RangeRead, expected_count: RecordCount
    ) -> None:
        source = source_of(stored_gzip(content))

        result = inspect_source(source, GZIPPED)

        assert source.reads == (expected_read,)
        assert result == InspectionResult(ITEM_ID_SCHEMA, expected_count)


class TestInspectorReuse:
    def test_keeps_no_state_between_objects(self) -> None:
        inspector = JsonLinesInspector(PLAIN, ROOMY)

        first = inspector.inspect(source_of(jsonl('{"a": 1}')))
        second = inspector.inspect(source_of(jsonl('{"b": "x"}', '{"b": "y"}')))

        assert first == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.exact(1)
        )
        assert second == InspectionResult(
            schema_of(("b", "string")), RecordCount.exact(2)
        )


class TestNestingDepthLimit:
    @pytest.mark.parametrize(("nesting", "expected_type"), DEPTH_LIMIT_CASES)
    def test_infers_a_record_nested_exactly_to_the_limit_counting_the_root_object(
        self, nesting: Nesting, expected_type: str
    ) -> None:
        data = jsonl(record_with(nesting(NESTING_BELOW_ROOT)))

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult(
            schema_of(("v", expected_type)), RecordCount.exact(1)
        )

    @pytest.mark.parametrize("nesting", NESTING_KINDS)
    def test_rejects_a_record_nested_one_level_beyond_the_limit(
        self, nesting: Nesting
    ) -> None:
        data = jsonl(ITEM, record_with(nesting(DEPTH_LIMIT)))

        with pytest.raises(InspectionError, match=r"line 2\b"):
            inspect_bytes(data, limits=ROOMY)

    @pytest.mark.parametrize(("line", "columns"), BRACKETS_WITHIN_STRINGS_CASES)
    def test_ignores_brackets_inside_string_values(
        self, line: str, columns: list[tuple[str, str]]
    ) -> None:
        assert infer(line) == schema_of(*columns)

    def test_measures_the_depth_of_each_line_on_its_own(self) -> None:
        line = record_with(nested_arrays(NESTING_BELOW_ROOT))

        result = inspect_bytes(jsonl(line, line), limits=ROOMY)

        assert result == InspectionResult(
            schema_of(("v", nested_array_type(NESTING_BELOW_ROOT))),
            RecordCount.exact(2),
        )

    @pytest.mark.parametrize(
        ("sibling", "columns"),
        [
            pytest.param("[1]", [("v", "array<array<bigint>>")], id="populated-arrays"),
            pytest.param("[]", [], id="empty-arrays"),
        ],
    )
    def test_measures_nesting_rather_than_the_number_of_sibling_brackets(
        self, sibling: str, columns: list[tuple[str, str]]
    ) -> None:
        line = record_with("[" + ", ".join([sibling] * BRACKET_FLOOD) + "]")

        assert infer(line) == schema_of(*columns)

    def test_leaves_out_empty_arrays_nested_exactly_to_the_limit(self) -> None:
        data = jsonl(record_with(nested_empty_arrays(NESTING_BELOW_ROOT)))

        result = inspect_bytes(data, limits=ROOMY)

        assert result == InspectionResult(Schema(()), RecordCount.exact(1))

    def test_rejects_empty_arrays_nested_one_level_beyond_the_limit(self) -> None:
        data = jsonl(ITEM, record_with(nested_empty_arrays(DEPTH_LIMIT)))

        with pytest.raises(InspectionError, match=r"line 2\b"):
            inspect_bytes(data, limits=ROOMY)


class TestAdversarialLinesAreRejectedPromptly:
    @pytest.mark.parametrize(
        ("data", "limits", "expected_read"), ADVERSARIAL_LINE_CASES
    )
    def test_rejects_an_unterminated_string_of_escaped_quotes_in_linear_time(
        self, data: bytes, limits: InspectionLimits, expected_read: RangeRead
    ) -> None:
        source = source_of(data)
        started_at = time.perf_counter()

        outcome = inspection_outcome(source, limits=limits)
        elapsed_seconds = time.perf_counter() - started_at

        assert source.reads == (expected_read,)
        assert isinstance(outcome, InspectionError)
        assert "line 1" in str(outcome)
        assert elapsed_seconds < PROMPT_SECONDS


MINIMAL_BUDGET_HEAD_BYTES = 100
MINIMAL_BUDGET = InspectionLimits(
    text_head_bytes=MINIMAL_BUDGET_HEAD_BYTES, exact_count_max_bytes=1
)


class TestMinimalExactCountBudget:
    @pytest.mark.parametrize("file_format", [PLAIN, GZIPPED], ids=["plain", "gzip"])
    def test_counts_an_empty_object_exactly_without_reading_it(
        self, file_format: JsonFormat
    ) -> None:
        source = source_of(b"")

        result = inspect_source(source, file_format, MINIMAL_BUDGET)

        assert source.reads == ()
        assert result == InspectionResult(Schema(()), RecordCount.exact(0))

    def test_estimates_the_count_of_a_large_object_from_the_head(self) -> None:
        source = source_of(TWENTY_BYTE_LINE * 1000)

        result = inspect_source(source, limits=MINIMAL_BUDGET)

        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(1000))

    @pytest.mark.parametrize("data", NO_COMPLETE_RECORD)
    def test_rejects_an_object_without_a_complete_record_in_the_head(
        self, data: bytes
    ) -> None:
        source = source_of(data)

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_source(source, limits=MINIMAL_BUDGET)

        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)

    def test_cannot_count_a_small_gzip_object_with_content(self) -> None:
        source = source_of(gzipped(TWENTY_BYTE_LINE * 3))

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(3))

    def test_reads_the_head_of_a_large_gzip_object_and_cannot_count_it(self) -> None:
        source = source_of(stored_gzip(TWENTY_BYTE_LINE * 1000))

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.size > MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())


class TestMinimalExactCountBudgetWithinTheHead:
    @pytest.mark.parametrize("line_count", [1, 3, 4])
    def test_counts_a_plain_object_covered_by_the_head_exactly(
        self, line_count: int
    ) -> None:
        source = source_of(TWENTY_BYTE_LINE * line_count)

        result = inspect_source(source, limits=MINIMAL_BUDGET)

        assert source.size == len(TWENTY_BYTE_LINE) * line_count
        assert source.size > MINIMAL_BUDGET.exact_count_max_bytes
        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(line_count))

    def test_counts_zero_records_exactly_for_a_plain_blank_only_object(self) -> None:
        source = source_of(b"  \r\n\n")

        result = inspect_source(source, limits=MINIMAL_BUDGET)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(Schema(()), RecordCount.exact(0))


class TestGzipObjectsWithEmptyContent:
    @pytest.mark.parametrize("member_count", [1, 3])
    @pytest.mark.parametrize(
        "limits",
        [
            pytest.param(MINIMAL_BUDGET, id="minimal-budget"),
            pytest.param(InspectionLimits(), id="default-budget"),
        ],
    )
    def test_counts_zero_records_exactly_whatever_the_budget(
        self, member_count: int, limits: InspectionLimits
    ) -> None:
        source = source_of(gzipped(b"") * member_count)

        result = inspect_source(source, GZIPPED, limits)

        assert 0 < source.size < limits.text_head_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(Schema(()), RecordCount.exact(0))


SMALL_BUDGET_LIMITS = [
    pytest.param(InspectionLimits(exact_count_max_bytes=1), id="default-head"),
    pytest.param(
        InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=1),
        id="4096-byte-head-and-1-byte-budget",
    ),
    pytest.param(
        InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=10),
        id="4096-byte-head-and-10-byte-budget",
    ),
    pytest.param(
        InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=20),
        id="4096-byte-head-and-20-byte-budget",
    ),
]


class TestGzipWindowBeyondTheExactBudget:
    @pytest.mark.parametrize("limits", SMALL_BUDGET_LIMITS)
    def test_infers_keys_found_after_the_exact_budget_from_the_decompressed_head(
        self, limits: InspectionLimits
    ) -> None:
        data = jsonl('{"a": 1}', '{"b": 2}', '{"c": 3}')
        source = source_of(gzipped(data))

        result = inspect_source(source, GZIPPED, limits)

        assert len(data) > limits.exact_count_max_bytes + 1
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            schema_of(("a", "bigint"), ("b", "bigint"), ("c", "bigint")),
            RecordCount.exact(3),
        )

    def test_infers_only_from_the_lines_inside_the_decompressed_head(self) -> None:
        limits = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=1)
        data = jsonl('{"a": 1}', '{"b": 2}', " " * 200, '{"c": 3}')
        source = source_of(gzipped(data))

        result = inspect_source(source, GZIPPED, limits)

        assert source.size < limits.text_head_bytes < len(data)
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            schema_of(("a", "bigint"), ("b", "bigint")), RecordCount.unknown()
        )

    @pytest.mark.parametrize(
        ("extra_bytes", "expected_count"),
        [
            pytest.param(
                b"", RecordCount.exact(2), id="decompressed-size-equals-the-budget"
            ),
            pytest.param(
                b"\n",
                RecordCount.exact(2),
                id="decompressed-size-one-byte-over-the-budget",
            ),
        ],
    )
    def test_counts_exactly_only_while_the_decompressed_text_fits_the_budget(
        self, extra_bytes: bytes, expected_count: RecordCount
    ) -> None:
        text = jsonl('{"a": 1}', '{"b": 2}')
        limits = InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=len(text))
        source = source_of(gzipped(text + extra_bytes))

        result = inspect_source(source, GZIPPED, limits)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            schema_of(("a", "bigint"), ("b", "bigint")), expected_count
        )


UNICODE_ONLY_WHITESPACE = [
    pytest.param(chr(code_point), id=f"U+{code_point:04X}")
    for code_point in (
        0x1C,
        0x1D,
        0x1E,
        0x1F,
        0x85,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
    )
]
BLANK_UNICODE_KEYS = [
    *UNICODE_ONLY_WHITESPACE,
    pytest.param("\u00a0\u3000", id="two-different-spaces"),
    pytest.param("\u2003 \t", id="em-space-then-ascii-whitespace"),
    pytest.param(" \u00a0\n", id="no-break-space-between-ascii-whitespace"),
]
INVISIBLE_NON_WHITESPACE = [
    pytest.param("\u200b", id="zero-width-space"),
    pytest.param("\u2060", id="word-joiner"),
    pytest.param("\u180e", id="mongolian-vowel-separator"),
]


class TestUnicodeWhitespaceKeys:
    @pytest.mark.parametrize("blank_key", BLANK_UNICODE_KEYS)
    def test_rejects_a_top_level_key_of_only_whitespace(self, blank_key: str) -> None:
        data = jsonl(json.dumps({"item_id": 1, blank_key: 2}))

        with pytest.raises(InspectionError):
            inspect_bytes(data, limits=ROOMY)

    @pytest.mark.parametrize("blank_key", ["\u00a0", "\u3000", "\u2003 \t"])
    def test_rejects_a_blank_top_level_key_seen_only_on_a_later_line(
        self, blank_key: str
    ) -> None:
        data = jsonl(json.dumps({"item_id": 1}), json.dumps({blank_key: 2}))

        with pytest.raises(InspectionError):
            inspect_bytes(data, limits=ROOMY)

    @pytest.mark.parametrize(
        ("key", "expected_name"),
        [
            pytest.param("\u00a0id", "\u00a0id", id="leading-no-break-space"),
            pytest.param("id\u3000", "id\u3000", id="trailing-ideographic-space"),
            pytest.param("\u00a0ID", "\u00a0id", id="lowercased-after-the-space"),
            pytest.param(" id ", " id ", id="ascii-padding"),
        ],
    )
    def test_keeps_whitespace_padding_around_a_name_verbatim(
        self, key: str, expected_name: str
    ) -> None:
        schema = infer(json.dumps({key: 1}))

        bigint = schema_of(("placeholder", "bigint")).columns[0].type
        assert schema == Schema((Column(expected_name, bigint),))

    @pytest.mark.parametrize(
        "key",
        [pytest.param("café", id="accented-letter"), *INVISIBLE_NON_WHITESPACE],
    )
    def test_keeps_a_non_ascii_key_that_is_not_whitespace(self, key: str) -> None:
        schema = infer(json.dumps({"item_id": 1, key: "x"}))

        assert schema == schema_of(("item_id", "bigint"), (key, "string"))

    @pytest.mark.parametrize("field_name", UNICODE_ONLY_WHITESPACE)
    def test_rejects_a_nested_field_of_only_whitespace_naming_the_column(
        self, field_name: str
    ) -> None:
        data = jsonl(json.dumps({"item_id": 1, "contact": {field_name: 1}}))

        with pytest.raises(InspectionError, match="contact"):
            inspect_bytes(data, limits=ROOMY)


class TestAsciiBlankKeys:
    @pytest.mark.parametrize(
        "blank_key",
        [
            pytest.param("\t", id="tab"),
            pytest.param("\n", id="line-feed"),
            pytest.param("\r", id="carriage-return"),
            pytest.param("\x0b", id="vertical-tab"),
            pytest.param("\x0c", id="form-feed"),
            pytest.param(" \t\n\r\x0b\x0c ", id="every-ascii-whitespace"),
        ],
    )
    def test_rejects_a_top_level_key_of_only_ascii_whitespace(
        self, blank_key: str
    ) -> None:
        data = jsonl(json.dumps({"item_id": 1, blank_key: 2}))

        with pytest.raises(InspectionError):
            inspect_bytes(data, limits=ROOMY)


GZIP_HEAD_BOUNDARY_CASES = [
    pytest.param(
        40,
        4096,
        40,
        [("a", "bigint"), ("b", "bigint")],
        RecordCount.exact(2),
        id="budget-above-the-head-text-fills-the-head",
    ),
    pytest.param(
        40,
        4096,
        41,
        [("a", "bigint")],
        RecordCount.exact(2),
        id="budget-above-the-head-text-one-byte-past-the-head",
    ),
    pytest.param(
        4096,
        40,
        4096,
        [("a", "bigint"), ("b", "bigint")],
        RecordCount.exact(2),
        id="head-above-the-budget-text-fills-the-head",
    ),
    pytest.param(
        4096,
        40,
        4097,
        [("a", "bigint")],
        RecordCount.unknown(),
        id="head-above-the-budget-text-one-byte-past-the-head",
    ),
    pytest.param(
        40,
        40,
        40,
        [("a", "bigint"), ("b", "bigint")],
        RecordCount.exact(2),
        id="budget-equals-the-head-text-fills-the-head",
    ),
    pytest.param(
        40,
        40,
        41,
        [("a", "bigint")],
        RecordCount.unknown(),
        id="budget-equals-the-head-text-one-byte-past-the-head",
    ),
]


class TestGzipUnterminatedLineAtTheHeadBoundary:
    @pytest.mark.parametrize(
        (
            "text_head_bytes",
            "exact_count_max_bytes",
            "text_length",
            "expected_columns",
            "expected_count",
        ),
        GZIP_HEAD_BOUNDARY_CASES,
    )
    def test_infers_from_an_unterminated_last_line_only_when_the_head_holds_all_of_it(
        self,
        text_head_bytes: int,
        exact_count_max_bytes: int,
        text_length: int,
        expected_columns: list[tuple[str, str]],
        expected_count: RecordCount,
    ) -> None:
        first_line = b'{"a": 1}\n'
        unterminated_line = b'{"b": 2}'
        padding = b" " * (text_length - len(first_line) - len(unterminated_line))
        limits = InspectionLimits(
            text_head_bytes=text_head_bytes, exact_count_max_bytes=exact_count_max_bytes
        )
        data = gzipped(first_line + unterminated_line + padding)

        result = inspect_bytes(data, GZIPPED, limits)

        assert result == InspectionResult(schema_of(*expected_columns), expected_count)


def struct_holding(entry: str) -> str:
    return '{"c": {' + entry + ', "ok": 1}}'


def array_of_structs_holding(entry: str) -> str:
    return '{"c": [{' + entry + ', "ok": 1}]}'


def nested_arrays_of_structs_holding(entry: str) -> str:
    return '{"c": [[{' + entry + ', "ok": 1}]]}'


def arrays_of_structs_ending_in(pairs: int, leaf: str) -> str:
    return '{"xs": ' + '[{"a": ' * pairs + leaf + "}]" * pairs + "}"


NULL_ONLY_CONTAINERS = [
    pytest.param(struct_holding, "struct<ok:bigint>", id="struct"),
    pytest.param(
        array_of_structs_holding, "array<struct<ok:bigint>>", id="array-of-structs"
    ),
    pytest.param(
        nested_arrays_of_structs_holding,
        "array<array<struct<ok:bigint>>>",
        id="nested-arrays-of-structs",
    ),
]
NULL_ONLY_VALUES = [
    pytest.param("null", id="null"),
    pytest.param("[]", id="empty-array"),
    pytest.param("[[]]", id="nested-empty-array"),
    pytest.param("{}", id="empty-struct"),
    pytest.param('{"d": null}', id="null-only-struct"),
    pytest.param('{"d": {"e": []}}', id="struct-of-a-struct-of-an-empty-array"),
]
TYPED_UNREPRESENTABLE_FIELD_CASES = [
    pytest.param(
        ['{"c": {"x-y": null}}', '{"c": {"x-y": 1}}'],
        "c",
        id="null-then-typed-in-a-struct",
    ),
    pytest.param(
        ['{"c": {"x-y": 1}}', '{"c": {"x-y": null}}'],
        "c",
        id="typed-then-null-in-a-struct",
    ),
    pytest.param(
        ['{"xs": [{"x-y": null}]}', '{"xs": [{"x-y": 1}]}'],
        "xs",
        id="null-then-typed-in-an-array-of-structs",
    ),
    pytest.param(
        ['{"xs": [[{"x-y": null}]]}', '{"xs": [[{"x-y": 1}]]}'],
        "xs",
        id="null-then-typed-in-nested-arrays-of-structs",
    ),
    pytest.param(
        ['{"xs": [{"a b": {"c": 1}, "k": 1}]}'],
        "xs",
        id="typed-struct-under-an-unrepresentable-name",
    ),
    pytest.param(
        ['{"xs": [{"a b": [1], "k": 1}]}'],
        "xs",
        id="typed-array-under-an-unrepresentable-name",
    ),
]
NESTED_ARRAY_FIRST_TYPED_OCCURRENCE_CASES = [
    pytest.param(
        ['{"xs": [[{"B": null, "a": 1}, {"b": 2}]]}'],
        [("xs", "array<array<struct<a:bigint,b:bigint>>>")],
        id="spelling-and-position-from-the-first-typed-occurrence-in-nested-arrays",
    ),
    pytest.param(
        ['{"xs": [[{"B": null}]]}', '{"xs": [[{"a": 1, "b": 2}]]}'],
        [("xs", "array<array<struct<a:bigint,b:bigint>>>")],
        id="spelling-and-position-from-the-first-typed-occurrence-across-lines",
    ),
    pytest.param(
        ['{"xs": [[{"B": null}], [{"b": 3}]]}'],
        [("xs", "array<array<struct<b:bigint>>>")],
        id="spelling-ignores-an-untyped-occurrence-in-the-first-inner-array",
    ),
    pytest.param(
        ['{"xs": [[{"b": 3}], [{"B": null}]]}'],
        [("xs", "array<array<struct<b:bigint>>>")],
        id="spelling-from-the-typed-first-occurrence",
    ),
]


class TestNullOnlyKeysInsideArraysOfStructs:
    @pytest.mark.parametrize("field_name", UNREPRESENTABLE_FIELD_NAMES)
    @pytest.mark.parametrize("value_text", NULL_ONLY_VALUES)
    @pytest.mark.parametrize(("container", "expected_type"), NULL_ONLY_CONTAINERS)
    def test_ignores_a_field_with_an_unrepresentable_name_that_has_no_type_evidence(
        self,
        field_name: str,
        value_text: str,
        container: Callable[[str], str],
        expected_type: str,
    ) -> None:
        line = container(f"{json.dumps(field_name)}: {value_text}")

        schema = infer(line)

        assert schema == schema_of(("c", expected_type))

    @pytest.mark.parametrize(
        ("lines", "column_name"), TYPED_UNREPRESENTABLE_FIELD_CASES
    )
    def test_rejects_an_unrepresentable_field_name_once_any_line_gives_it_evidence(
        self, lines: list[str], column_name: str
    ) -> None:
        with pytest.raises(InspectionError, match=column_name):
            infer(*lines)

    @pytest.mark.parametrize(
        ("lines", "columns"), NESTED_ARRAY_FIRST_TYPED_OCCURRENCE_CASES
    )
    def test_spells_and_orders_fields_inside_nested_arrays_by_first_typed_occurrence(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        assert infer(*lines) == schema_of(*columns)

    @pytest.mark.parametrize("pairs", [1, 25, 49])
    def test_infers_no_column_from_arrays_of_structs_holding_only_a_null(
        self, pairs: int
    ) -> None:
        result = inspect_bytes(
            jsonl(arrays_of_structs_ending_in(pairs, "null")), limits=ROOMY
        )

        assert result == InspectionResult(Schema(()), RecordCount.exact(1))

    @pytest.mark.parametrize("leaf", ["null", "1"])
    def test_rejects_arrays_of_structs_nested_beyond_the_json_depth_limit(
        self, leaf: str
    ) -> None:
        data = jsonl(arrays_of_structs_ending_in(50, leaf))

        with pytest.raises(InspectionError, match="nested deeper than 100 levels"):
            inspect_bytes(data, limits=ROOMY)

    def test_infers_a_column_from_the_deepest_arrays_of_structs_the_depth_limit_allows(
        self,
    ) -> None:
        result = inspect_bytes(
            jsonl(arrays_of_structs_ending_in(49, "1")), limits=ROOMY
        )

        assert result.schema.names == ("xs",)
        assert result.record_count == RecordCount.exact(1)


class TestNullOnlyBlankTopLevelKeys:
    @pytest.mark.parametrize("blank_key", ["", " ", "\t", " \t\x0b\x0c ", "\r\n"])
    @pytest.mark.parametrize("value_text", NULL_ONLY_VALUES)
    def test_ignores_an_ascii_blank_key_that_has_no_type_evidence(
        self, blank_key: str, value_text: str
    ) -> None:
        line = '{"item_id": 1, ' + json.dumps(blank_key) + ": " + value_text + "}"

        assert infer(line) == ITEM_ID_SCHEMA

    @pytest.mark.parametrize("blank_key", BLANK_UNICODE_KEYS)
    def test_ignores_a_unicode_blank_key_that_has_no_type_evidence(
        self, blank_key: str
    ) -> None:
        line = json.dumps({"item_id": 1, blank_key: None})

        assert infer(line) == ITEM_ID_SCHEMA

    @pytest.mark.parametrize("blank_key", ["", " ", "\u00a0", "\u3000"])
    def test_rejects_a_blank_key_once_a_later_line_gives_it_evidence(
        self, blank_key: str
    ) -> None:
        lines = [
            json.dumps({"item_id": 1, blank_key: None}),
            json.dumps({blank_key: 2}),
        ]

        with pytest.raises(InspectionError):
            infer(*lines)


def encoded(content: bytes, file_format: JsonFormat) -> bytes:
    if file_format.compression is Compression.GZIP:
        return gzipped(content)

    return content


BOTH_FORMATS = [pytest.param(PLAIN, id="plain"), pytest.param(GZIPPED, id="gzip")]
NULL_ONLY_RECORD = '{"note": null}'
BLANK_ONLY_OBJECT = b"  \n\t\t\r\n \t \n\r\n\n"
EMPTY_VALUES = {
    "empty-array": "[]",
    "empty-object": "{}",
    "array-of-null": "[null]",
    "object-of-null": '{"b": null}',
    "object-of-empty-object": '{"b": {}}',
    "nested-empty-containers": "[[], [{}]]",
}
EMPTY_EVIDENCE_LINES = [
    pytest.param(["{}", "{}", "{}"], id="empty-objects"),
    pytest.param(
        ['{"sku": null}', '{"sku": null, "note": null}'],
        id="null-only-top-level-fields",
    ),
    pytest.param(
        ['{"sku": null}', '{"note": null}', '{"sku": null, "price": null}', "{}"],
        id="columns-null-in-every-line-mixed-across-lines",
    ),
    pytest.param(['{"": null}'], id="blank-key-that-is-only-ever-null"),
    *(
        pytest.param([record_with(value)], id=name)
        for name, value in EMPTY_VALUES.items()
    ),
    pytest.param(
        [
            "{"
            + ", ".join(f'"{name}": {value}' for name, value in EMPTY_VALUES.items())
            + "}"
        ],
        id="every-empty-value-under-its-own-key",
    ),
]
TYPED_LINE_CUT_BY_THE_HEAD = b'{"a": 1,"b":2}\n'
HEAD_ENDING_INSIDE_A_TYPED_LINE = (
    NULL_ONLY_LINE * 6 + TYPED_LINE_CUT_BY_THE_HEAD + NULL_ONLY_LINE * 93
)
EMPTY_HEAD_CASES = [
    pytest.param(
        PLAIN,
        NULL_ONLY_LINE * 1000,
        SMALL,
        RecordCount.estimated(1000),
        id="plain-null-only-records",
    ),
    pytest.param(
        GZIPPED,
        gzipped(NULL_ONLY_LINE * 20),
        SMALL,
        RecordCount.unknown(),
        id="gzip-null-only-records-beyond-the-budget",
    ),
    pytest.param(
        GZIPPED,
        stored_gzip(NULL_ONLY_LINE * 1000),
        SMALL,
        RecordCount.unknown(),
        id="gzip-null-only-records-with-a-large-compressed-size",
    ),
    pytest.param(
        PLAIN,
        HEAD_ENDING_INSIDE_A_TYPED_LINE,
        SMALL,
        RecordCount.estimated(100),
        id="plain-typed-value-only-on-the-cut-line",
    ),
    pytest.param(
        GZIPPED,
        gzipped(HEAD_ENDING_INSIDE_A_TYPED_LINE),
        MINIMAL_BUDGET,
        RecordCount.unknown(),
        id="gzip-typed-value-only-on-the-cut-line",
    ),
]
TYPED_VALUE_CASES = [
    pytest.param('{"a": [null, false]}', "array<boolean>", id="array-with-a-boolean"),
    pytest.param(
        '{"a": {"b": ""}}', "struct<b:string>", id="struct-with-an-empty-string"
    ),
    pytest.param('{"a": ""}', "string", id="empty-string"),
    pytest.param('{"a": 0}', "bigint", id="zero"),
]
STACK_EXHAUSTING_DEPTH = 200_000
STACK_EXHAUSTING_LIMITS = InspectionLimits(
    text_head_bytes=500_000, exact_count_max_bytes=500_000
)
NON_OBJECT_LINES = {
    "null": "null",
    "array": "[]",
    "number": "1",
    "string": '"x"',
    "boolean": "true",
}
PARSE_FAILURE_CASES = [
    pytest.param(
        jsonl(NULL_ONLY_RECORD, '{"note": nul', NULL_ONLY_RECORD),
        PLAIN,
        SMALL,
        id="malformed-line-among-null-only-lines",
    ),
    *(
        pytest.param(
            jsonl(NULL_ONLY_RECORD, line, NULL_ONLY_RECORD),
            PLAIN,
            SMALL,
            id=f"{name}-line-among-null-only-lines",
        )
        for name, line in NON_OBJECT_LINES.items()
    ),
    pytest.param(
        NULL_ONLY_LINE + b'{"no\xffte": null}\n',
        PLAIN,
        SMALL,
        id="invalid-utf8-in-a-null-only-object",
    ),
    pytest.param(NULL_ONLY_LINE, GZIPPED, SMALL, id="plain-text-under-a-gzip-format"),
    pytest.param(
        gzipped(NULL_ONLY_LINE * 3)[:-5],
        GZIPPED,
        SMALL,
        id="truncated-gzip-read-whole",
    ),
    pytest.param(
        b"\n" * 300, PLAIN, SMALL, id="blank-only-text-longer-than-the-head-window"
    ),
    pytest.param(
        gzipped(b"\n" * 300),
        GZIPPED,
        SMALL,
        id="blank-only-gzip-text-longer-than-the-head-window",
    ),
    pytest.param(
        jsonl(NULL_ONLY_RECORD, record_with(nested_empty_arrays(DEPTH_LIMIT))),
        PLAIN,
        ROOMY,
        id="line-nested-deeper-than-the-limit",
    ),
    pytest.param(
        jsonl(record_with(nested_empty_arrays(STACK_EXHAUSTING_DEPTH))),
        PLAIN,
        STACK_EXHAUSTING_LIMITS,
        id="line-nested-beyond-the-json-decoder-stack",
    ),
]


class TestEmptyEvidenceWhenReadWhole:
    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    @pytest.mark.parametrize("lines", EMPTY_EVIDENCE_LINES)
    def test_records_without_a_typed_value_are_empty_with_an_exact_count(
        self, file_format: JsonFormat, lines: list[str]
    ) -> None:
        data = encoded(jsonl(*lines), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result == InspectionResult.empty(RecordCount.exact(len(lines)))
        assert result.is_empty

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_a_blank_only_object_is_empty_with_a_zero_count(
        self, file_format: JsonFormat
    ) -> None:
        data = encoded(BLANK_ONLY_OBJECT, file_format)

        result = inspect_bytes(data, file_format)

        assert result == InspectionResult.empty(RecordCount.exact(0))
        assert result.is_empty

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_reads_nothing_from_a_zero_byte_object(
        self, file_format: JsonFormat
    ) -> None:
        source = source_of(b"")

        result = inspect_source(source, file_format)

        assert source.reads == ()
        assert result == InspectionResult.empty(RecordCount.exact(0))
        assert result.is_empty


class TestEmptyEvidenceFromTheHead:
    @pytest.mark.parametrize(
        ("file_format", "data", "limits", "expected_count"), EMPTY_HEAD_CASES
    )
    def test_reports_empty_evidence_with_the_count_the_head_allows(
        self,
        file_format: JsonFormat,
        data: bytes,
        limits: InspectionLimits,
        expected_count: RecordCount,
    ) -> None:
        result = inspect_bytes(data, file_format, limits)

        assert result == InspectionResult.empty(expected_count)
        assert result.is_empty


class TestTypedEvidenceIsNeverEmpty:
    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_a_typed_value_after_many_null_only_lines_gives_a_column(
        self, file_format: JsonFormat
    ) -> None:
        lines = [NULL_ONLY_RECORD] * 50 + ['{"a": 0}']
        data = encoded(jsonl(*lines), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.exact(51)
        )
        assert not result.is_empty

    @pytest.mark.parametrize(("line", "type_text"), TYPED_VALUE_CASES)
    def test_any_typed_value_anywhere_in_a_record_gives_a_column(
        self, line: str, type_text: str
    ) -> None:
        result = inspect_bytes(jsonl(NULL_ONLY_RECORD, line), limits=ROOMY)

        assert result == InspectionResult(
            schema_of(("a", type_text)), RecordCount.exact(2)
        )
        assert not result.is_empty

    def test_a_typed_record_inside_the_head_gives_a_column_beyond_the_budget(
        self,
    ) -> None:
        data = NULL_ONLY_LINE * 5 + b'{"a": 0}\n' + NULL_ONLY_LINE * 100

        result = inspect_bytes(data)

        assert result.schema == schema_of(("a", "bigint"))
        assert not result.is_empty


class TestParseFailuresAreNeverEmpty:
    @pytest.mark.parametrize(("data", "file_format", "limits"), PARSE_FAILURE_CASES)
    def test_raises_an_inspection_error_instead_of_returning_a_result(
        self, data: bytes, file_format: JsonFormat, limits: InspectionLimits
    ) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(data, file_format, limits)

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_names_the_missing_record_when_blank_text_exceeds_the_head_window(
        self, file_format: JsonFormat
    ) -> None:
        data = blank_object(file_format, 300)

        with pytest.raises(InspectionError, match="no complete record"):
            inspect_bytes(data, file_format)

    @pytest.mark.parametrize("depth", [DEPTH_LIMIT, STACK_EXHAUSTING_DEPTH])
    def test_names_the_nesting_when_a_line_is_nested_too_deeply(
        self, depth: int
    ) -> None:
        data = jsonl(record_with(nested_empty_arrays(depth)))

        with pytest.raises(InspectionError, match="nested deeper"):
            inspect_bytes(data, limits=STACK_EXHAUSTING_LIMITS)


TRUNCATION_LIMITS = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=100)
TYPED_RECORD = jsonl('{"item_id": 1}')
SECOND_TYPED_RECORD = jsonl('{"item_id": 2}')
PADDING = b" " * 200
TRUNCATED_GZIP_CASES = [
    pytest.param(
        gzipped(b"{}\n" + b" " * 98)[:-8],
        id="empty-record-padded-to-one-byte-past-the-limit-without-a-trailer",
    ),
    pytest.param(
        gzipped(TYPED_RECORD + PADDING)[:-8],
        id="typed-record-then-padding-without-a-trailer",
    ),
    pytest.param(
        gzipped(NULL_ONLY_LINE + PADDING)[:-8],
        id="null-only-record-then-padding-without-a-trailer",
    ),
    pytest.param(
        gzipped(TYPED_RECORD + PADDING)[:-1],
        id="typed-record-missing-the-last-trailer-byte",
    ),
    pytest.param(
        gzipped(TYPED_RECORD) + gzipped(SECOND_TYPED_RECORD + PADDING)[:-8],
        id="typed-last-member-without-a-trailer",
    ),
    pytest.param(
        gzipped(NULL_ONLY_LINE) + gzipped(NULL_ONLY_LINE + PADDING)[:-8],
        id="null-only-last-member-without-a-trailer",
    ),
    pytest.param(
        gzipped(TYPED_RECORD + PADDING) + gzipped(SECOND_TYPED_RECORD)[:-8],
        id="short-last-member-without-a-trailer-after-a-member-over-the-limit",
    ),
]
COMPLETE_GZIP_OVER_THE_LIMIT_CASES = [
    pytest.param(gzipped(TYPED_RECORD + PADDING), ITEM_ID_SCHEMA, id="typed-record"),
    pytest.param(gzipped(NULL_ONLY_LINE + PADDING), Schema(()), id="null-only-record"),
]


def peak_bytes_while_rejecting_truncation(
    source: InMemoryByteSource, limits: InspectionLimits
) -> int:
    tracemalloc.start()
    try:
        with pytest.raises(InspectionError, match="truncated gzip stream"):
            inspect_source(source, GZIPPED, limits)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    return peak_bytes


class TestTruncatedGzipReadWhole:
    @pytest.mark.parametrize("data", TRUNCATED_GZIP_CASES)
    def test_rejects_a_truncated_stream_whatever_the_size_of_its_decoded_text(
        self, data: bytes
    ) -> None:
        source = source_of(data)

        with pytest.raises(InspectionError, match="truncated gzip stream"):
            inspect_source(source, GZIPPED, TRUNCATION_LIMITS)

        assert source.reads == (RangeRead(0, source.size),)

    def test_rejects_a_truncated_bomb_without_holding_its_decoded_text(self) -> None:
        bomb = gzip.compress(
            TYPED_RECORD + b" " * BOMB_DECOMPRESSED_BYTES, compresslevel=1, mtime=0
        )
        source = source_of(bomb[:-8])

        peak_bytes = peak_bytes_while_rejecting_truncation(source, BOMB_LIMITS)

        assert source.reads == (RangeRead(0, source.size),)
        assert peak_bytes < BOMB_MEMORY_BUDGET_BYTES

    @pytest.mark.parametrize(("data", "schema"), COMPLETE_GZIP_OVER_THE_LIMIT_CASES)
    def test_accepts_a_complete_stream_whose_decoded_text_exceeds_the_limits(
        self, data: bytes, schema: Schema
    ) -> None:
        source = source_of(data)

        result = inspect_source(source, GZIPPED, TRUNCATION_LIMITS)

        assert source.size <= TRUNCATION_LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(schema, RecordCount.unknown())

    def test_accepts_the_cut_head_of_a_large_object_without_further_reads(self) -> None:
        lines = (f'{{"item_id": {number}}}' for number in range(200))
        source = source_of(gzipped(jsonl(*lines)))

        result = inspect_source(source, GZIPPED, TRUNCATION_LIMITS)

        assert source.size > TRUNCATION_LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, TRUNCATION_LIMITS.text_head_bytes),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())


SINGLE_BYTE_LIMITS = InspectionLimits(text_head_bytes=1, exact_count_max_bytes=1)
CUT_GZIP_LIMITS = InspectionLimits(text_head_bytes=20, exact_count_max_bytes=1)
CUT_PREFIX_CASES = [
    pytest.param(
        gzipped(b"") * 3, GZIPPED, CUT_GZIP_LIMITS, id="three-empty-gzip-members"
    ),
]


class TestCutPrefixIsNeverEmptyEvidence:
    @pytest.mark.parametrize(("data", "file_format", "limits"), CUT_PREFIX_CASES)
    def test_rejects_a_head_that_ends_before_any_text(
        self, data: bytes, file_format: JsonFormat, limits: InspectionLimits
    ) -> None:
        source = source_of(data)

        with pytest.raises(InspectionError, match="no complete record"):
            inspect_source(source, file_format, limits)

        assert source.size > limits.text_head_bytes
        assert source.reads == (RangeRead(0, limits.text_head_bytes),)


GZIP_TEXT_BOUNDARY = TWENTY_BYTE_LINE * 5
GZIP_COUNT_BOUNDARY_CASES = [
    pytest.param(
        100, 1, RecordCount.exact(5), id="text-equals-the-head-over-a-one-byte-budget"
    ),
    pytest.param(
        200, 1, RecordCount.exact(5), id="text-inside-the-head-over-a-one-byte-budget"
    ),
    pytest.param(
        100,
        99,
        RecordCount.exact(5),
        id="text-equals-the-head-one-byte-over-the-budget",
    ),
    pytest.param(
        99,
        1,
        RecordCount.unknown(),
        id="text-one-byte-past-the-head-over-a-one-byte-budget",
    ),
    pytest.param(
        99,
        99,
        RecordCount.unknown(),
        id="text-one-byte-past-the-head-and-the-budget",
    ),
    pytest.param(
        99,
        100,
        RecordCount.exact(5),
        id="text-one-byte-past-the-head-equals-the-budget",
    ),
    pytest.param(
        50, 100, RecordCount.exact(5), id="text-far-past-the-head-equals-the-budget"
    ),
]


class TestGzipCountWhenTheWholeDecodedTextIsInHand:
    @pytest.mark.parametrize(
        ("text_head_bytes", "exact_count_max_bytes", "expected_count"),
        GZIP_COUNT_BOUNDARY_CASES,
    )
    def test_counts_exactly_when_the_text_fits_the_head_and_keeps_the_budget_rule_beyond_it(
        self,
        text_head_bytes: int,
        exact_count_max_bytes: int,
        expected_count: RecordCount,
    ) -> None:
        limits = InspectionLimits(
            text_head_bytes=text_head_bytes, exact_count_max_bytes=exact_count_max_bytes
        )
        source = source_of(gzipped(GZIP_TEXT_BOUNDARY))

        result = inspect_source(source, GZIPPED, limits)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, expected_count)

    def test_counts_records_without_type_evidence_exactly_under_a_one_byte_budget(
        self,
    ) -> None:
        source = source_of(gzipped(NULL_ONLY_LINE * 3))

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult.empty(RecordCount.exact(3))

    def test_counts_records_across_gzip_members_under_a_one_byte_budget(self) -> None:
        data = gzipped(jsonl('{"a": 1}')) + gzipped(jsonl('{"b": 2}'))
        source = source_of(data)

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            schema_of(("a", "bigint"), ("b", "bigint")), RecordCount.exact(2)
        )


EMPTY_MEMBER_COUNT = 120_000
TRAILING_MEMBER_COUNT = 1_000
OVERSIZED_DECODED_HEAD_LINES = 20_000
MEMBER_LINE_COUNTS = (1, 7, 300, 4_000, 12_000, 5_000) * 4
FITTING_HEAD_OBJECT = gzipped(TYPED_RECORD) * TRAILING_MEMBER_COUNT
OVERSIZED_HEAD_OBJECT = (
    gzipped(TYPED_RECORD * OVERSIZED_DECODED_HEAD_LINES) + FITTING_HEAD_OBJECT
)
TRUNCATED_MANY_MEMBER_CASES = [
    pytest.param(data, missing_bytes, id=f"{name}-missing-{missing_bytes}-bytes")
    for name, data in (
        ("head-within-the-limit", FITTING_HEAD_OBJECT),
        ("head-over-the-limit", OVERSIZED_HEAD_OBJECT),
    )
    for missing_bytes in (1, 8, 20, 34)
]


def item_lines(first_item_id: int, line_count: int) -> bytes:
    return jsonl(
        *(
            f'{{"item_id": {item_id}}}'
            for item_id in range(first_item_id, first_item_id + line_count)
        )
    )


def stored_members_of_uneven_sizes() -> bytes:
    first_item_ids = accumulate(MEMBER_LINE_COUNTS, initial=0)

    return b"".join(
        stored_gzip(item_lines(first_item_id, line_count))
        for first_item_id, line_count in zip(
            first_item_ids, MEMBER_LINE_COUNTS, strict=False
        )
    )


def whole_object_limits(source: InMemoryByteSource) -> InspectionLimits:
    return InspectionLimits(text_head_bytes=100, exact_count_max_bytes=source.size)


class TestGzipDrainingWithManyMembers:
    def test_holds_a_small_share_of_the_object_while_draining_many_empty_members(
        self,
    ) -> None:
        data = (
            gzipped(jsonl('{"item_id": 1}'))
            + gzipped(b"") * EMPTY_MEMBER_COUNT
            + gzipped(jsonl('{"item_id": 2}'))
        )
        source = source_of(data)

        result, peak_bytes = inspect_tracing_memory(
            source, GZIPPED, whole_object_limits(source)
        )

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(2))
        assert peak_bytes < source.size // 2

    def test_leaves_the_count_unknown_when_many_members_follow_a_head_over_the_limit(
        self,
    ) -> None:
        source = source_of(OVERSIZED_HEAD_OBJECT)

        result = inspect_source(source, GZIPPED, whole_object_limits(source))

        assert len(TYPED_RECORD * OVERSIZED_DECODED_HEAD_LINES) > source.size
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    @pytest.mark.parametrize(("data", "missing_bytes"), TRUNCATED_MANY_MEMBER_CASES)
    def test_rejects_a_cut_final_member_after_many_complete_members(
        self, data: bytes, missing_bytes: int
    ) -> None:
        source = source_of(data[:-missing_bytes])

        with pytest.raises(InspectionError, match="truncated gzip stream"):
            inspect_source(source, GZIPPED, whole_object_limits(source))

        assert source.reads == (RangeRead(0, source.size),)

    def test_counts_records_across_members_of_uneven_sizes(self) -> None:
        source = source_of(stored_members_of_uneven_sizes())

        result = inspect_source(source, GZIPPED, whole_object_limits(source))

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            ITEM_ID_SCHEMA, RecordCount.exact(sum(MEMBER_LINE_COUNTS))
        )


KELVIN_VALUES = {"kelvin": '{"\\u212a": []}', "empty": "[]", "typed": '{"k": 1}'}
KELVIN_ORDERS = [
    pytest.param(order, id="-".join(order)) for order in permutations(KELVIN_VALUES)
]
UNTYPED_VALUES = [
    pytest.param("null", id="null"),
    pytest.param("[]", id="empty-array"),
    pytest.param("{}", id="empty-struct"),
    pytest.param("[[]]", id="nested-empty-array"),
    pytest.param('{"x": null}', id="null-only-struct"),
    pytest.param("[null]", id="null-element-array"),
]


def kelvin_values(order: tuple[str, ...]) -> list[str]:
    return [KELVIN_VALUES[name] for name in order]


class TestUntypedValuesContributeNothingWhateverTheirOrder:
    @pytest.mark.parametrize("order", KELVIN_ORDERS)
    def test_keeps_only_the_typed_struct_of_a_column(
        self, order: tuple[str, ...]
    ) -> None:
        lines = [f'{{"a": {value}}}' for value in kelvin_values(order)]

        schema = infer(*lines)

        assert schema == schema_of(("a", "struct<k:bigint>"))

    @pytest.mark.parametrize("order", KELVIN_ORDERS)
    def test_keeps_only_the_typed_struct_among_the_elements_of_one_array(
        self, order: tuple[str, ...]
    ) -> None:
        line = '{"a": [' + ", ".join(kelvin_values(order)) + "]}"

        schema = infer(line)

        assert schema == schema_of(("a", "array<struct<k:bigint>>"))

    @pytest.mark.parametrize("order", KELVIN_ORDERS)
    def test_keeps_only_the_typed_struct_among_arrays_on_separate_lines(
        self, order: tuple[str, ...]
    ) -> None:
        lines = [f'{{"a": [{value}]}}' for value in kelvin_values(order)]

        schema = infer(*lines)

        assert schema == schema_of(("a", "array<struct<k:bigint>>"))

    @pytest.mark.parametrize("order", KELVIN_ORDERS)
    def test_keeps_only_the_typed_struct_of_a_struct_field(
        self, order: tuple[str, ...]
    ) -> None:
        lines = [f'{{"a": {{"f": {value}}}}}' for value in kelvin_values(order)]

        schema = infer(*lines)

        assert schema == schema_of(("a", "struct<f:struct<k:bigint>>"))

    @pytest.mark.parametrize("untyped_value", UNTYPED_VALUES)
    def test_drops_an_untyped_field_beside_a_typed_one_in_the_same_struct(
        self, untyped_value: str
    ) -> None:
        line = '{"a": {"\\u212a": ' + untyped_value + ', "k": 1}}'

        schema = infer(line)

        assert schema == schema_of(("a", "struct<k:bigint>"))

    @pytest.mark.parametrize("untyped_value", UNTYPED_VALUES)
    def test_drops_an_untyped_field_beside_a_typed_one_in_an_array_of_structs(
        self, untyped_value: str
    ) -> None:
        line = '{"a": [{"\\u212a": ' + untyped_value + ', "k": 1}]}'

        schema = infer(line)

        assert schema == schema_of(("a", "array<struct<k:bigint>>"))

    @BOTH_ORDERS
    @pytest.mark.parametrize("untyped_value", ["[]", "[[]]"])
    def test_never_lets_the_spelling_of_an_untyped_field_win_over_a_typed_spelling(
        self, untyped_value: str, is_reversed: bool
    ) -> None:
        lines = ordered(
            ['{"a": {"B": ' + untyped_value + "}}", '{"a": {"b": 1}}'], is_reversed
        )

        schema = infer(*lines)

        assert schema == schema_of(("a", "struct<b:bigint>"))

    @BOTH_ORDERS
    def test_never_lets_the_spelling_of_an_untyped_field_win_inside_arrays_of_structs(
        self, is_reversed: bool
    ) -> None:
        lines = ordered(['{"a": [{"B": []}]}', '{"a": [{"b": 1}]}'], is_reversed)

        schema = infer(*lines)

        assert schema == schema_of(("a", "array<struct<b:bigint>>"))


HEAD_WIDE_LINE = b'{"item_id": 1}'.ljust(99) + b"\n"
HEAD_WIDE_LINES = HEAD_WIDE_LINE * 10
GZIP_MARK_COUNT_CASES = [
    pytest.param(b"", 98, RecordCount.exact(1), id="no-mark-text-inside-the-head"),
    pytest.param(b"", 100, RecordCount.exact(1), id="no-mark-text-equals-the-head"),
    pytest.param(
        b"", 101, RecordCount.unknown(), id="no-mark-text-one-byte-past-the-head"
    ),
    pytest.param(
        BYTE_ORDER_MARK, 98, RecordCount.exact(1), id="mark-text-inside-the-head"
    ),
    pytest.param(
        BYTE_ORDER_MARK, 100, RecordCount.exact(1), id="mark-text-equals-the-head"
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        101,
        RecordCount.unknown(),
        id="mark-text-one-byte-past-the-head",
    ),
]
PLAIN_MARK_WHOLE_OBJECT_CASES = [
    pytest.param(b"", 100, id="no-mark-text-equals-the-head"),
    pytest.param(BYTE_ORDER_MARK, 98, id="mark-text-inside-the-head"),
    pytest.param(BYTE_ORDER_MARK, 100, id="mark-text-equals-the-head"),
]
MARK_PREFIXES = [
    pytest.param(b"", id="no-mark"),
    pytest.param(BYTE_ORDER_MARK, id="mark"),
]


class TestByteOrderMarkDoesNotCountAgainstTheHead:
    @pytest.mark.parametrize(
        ("prefix", "text_length", "expected_count"), GZIP_MARK_COUNT_CASES
    )
    def test_counts_a_gzip_object_exactly_when_its_text_fits_the_head_with_or_without_a_mark(
        self, prefix: bytes, text_length: int, expected_count: RecordCount
    ) -> None:
        source = source_of(gzipped(prefix + TYPED_RECORD.ljust(text_length)))

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, expected_count)

    @pytest.mark.parametrize("prefix", MARK_PREFIXES)
    def test_infers_from_a_full_head_of_text_of_a_gzip_object_after_the_mark(
        self, prefix: bytes
    ) -> None:
        source = source_of(gzipped(prefix + HEAD_WIDE_LINES))

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.size <= MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    @pytest.mark.parametrize("prefix", MARK_PREFIXES)
    def test_reads_a_full_head_of_text_after_the_mark_of_a_large_plain_object(
        self, prefix: bytes
    ) -> None:
        source = source_of(prefix + HEAD_WIDE_LINES)

        result = inspect_source(source, PLAIN, MINIMAL_BUDGET)

        assert source.bytes_read == MINIMAL_BUDGET_HEAD_BYTES + len(prefix)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.estimated(10))

    @pytest.mark.parametrize(("prefix", "text_length"), PLAIN_MARK_WHOLE_OBJECT_CASES)
    def test_reads_and_counts_exactly_a_plain_object_whose_text_fits_the_head(
        self, prefix: bytes, text_length: int
    ) -> None:
        source = source_of(prefix + TYPED_RECORD.ljust(text_length))

        result = inspect_source(source, PLAIN, MINIMAL_BUDGET)

        assert source.bytes_read == source.size
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.exact(1))


SKU_ENTRY = '"sku": "a"'
COMMA_NAMES = [
    pytest.param("a,b", id="inside-the-name"),
    pytest.param(",a", id="leading"),
    pytest.param("a,", id="trailing"),
    pytest.param(",", id="alone"),
    pytest.param("a, b", id="beside-a-space"),
    pytest.param("a,,b", id="repeated"),
    pytest.param("price,net,tax", id="several"),
]
COMMA_TYPED_VALUES = [
    pytest.param("1", id="integer"),
    pytest.param('"text"', id="string"),
    pytest.param("true", id="boolean"),
    pytest.param("1.5", id="float"),
    pytest.param("[1]", id="array"),
    pytest.param("[null, 1]", id="array-with-a-null-element"),
    pytest.param('{"c": 1}', id="struct"),
    pytest.param('{"x": [], "c": 1}', id="struct-with-an-untyped-field"),
    pytest.param('[{"c": 1}]', id="array-of-structs"),
]
COMMA_SPELLING_CASES = [
    pytest.param(
        ['{"A,B": null}', '{"a,b": 1}'],
        "a,b",
        "A,B",
        id="untyped-spelling-before-the-typed-one",
    ),
    pytest.param(
        ['{"a,b": null}', '{"A,B": 1}'],
        "A,B",
        "a,b",
        id="untyped-lowercase-spelling-before-the-typed-uppercase-one",
    ),
    pytest.param(
        ['{"A,B": 1}', '{"a,b": 2}'], "A,B", "a,b", id="typed-spelling-seen-first"
    ),
    pytest.param(
        ['{"a,b": null, "A,B": 1}'],
        "A,B",
        "a,b",
        id="untyped-spelling-before-the-typed-one-in-one-record",
    ),
    pytest.param(
        ['{"A,B": [], "a,b": 1}', '{"A,B": 2}'],
        "a,b",
        "A,B",
        id="later-typed-spelling-never-replaces-the-first-typed-one",
    ),
]
COMMA_KEY_LINES = [
    '{"sku": "a"}',
    '{"a,b": null}',
    '{"A,B": []}',
    '{"sku": "b", "a,b": 3}',
]
COMMA_KEY_LINE_ORDERS = [
    pytest.param(list(order), id=f"order-{position}")
    for position, order in enumerate(permutations(COMMA_KEY_LINES))
]
COMMA_KEY_SPELLINGS = ["a,b", "A,B", "x,y"]
COMMA_VALUE_TEXTS = [*WITHOUT_TYPE_EVIDENCE, "1", '"text"', "[2]", '{"c": 3}']
SKU_SCHEMA = schema_of(("sku", "string"))
COMMA_FREE_NAMES = [
    pytest.param("a b", id="space"),
    pytest.param("a:b", id="colon"),
    pytest.param("a<b", id="angle-bracket"),
    pytest.param("a;b", id="semicolon"),
    pytest.param("café", id="non-ascii"),
    pytest.param("a\uff0cb", id="fullwidth-comma"),
]
NESTED_COMMA_CONTAINERS = [
    pytest.param(struct_holding, id="struct"),
    pytest.param(array_of_structs_holding, id="array-of-structs"),
    pytest.param(nested_arrays_of_structs_holding, id="nested-arrays-of-structs"),
]


def rejection_message(data: bytes, file_format: JsonFormat = PLAIN) -> str:
    with pytest.raises(InspectionError) as raised:
        inspect_bytes(data, file_format, ROOMY)

    return str(raised.value)


def braced(entries: list[str]) -> str:
    return "{" + ", ".join(entries) + "}"


@st.composite
def comma_record_pairs(draw: st.DrawFn) -> PairedText:
    entries = draw(
        st.lists(
            st.tuples(
                st.sampled_from(COMMA_KEY_SPELLINGS),
                st.sampled_from(COMMA_VALUE_TEXTS),
            ),
            max_size=3,
            unique_by=lambda entry: entry[0],
        )
    )
    sku_position = draw(st.integers(min_value=0, max_value=3))
    tagged_entries = [
        (entry_text(key, value_text), value_text not in WITHOUT_TYPE_EVIDENCE)
        for key, value_text in entries
    ]
    tagged_entries.insert(sku_position, (SKU_ENTRY, True))

    return (
        braced([entry for entry, is_typed in tagged_entries if is_typed]),
        braced([entry for entry, _ in tagged_entries]),
    )


class TestTypedCommaKeys:
    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    @pytest.mark.parametrize("name", COMMA_NAMES)
    def test_rejects_the_key_naming_the_column_and_the_comma(
        self, name: str, file_format: JsonFormat
    ) -> None:
        data = encoded(jsonl(json.dumps({"sku": "a", name: 1})), file_format)

        message = rejection_message(data, file_format)

        assert name in message
        assert "','" in message

    @pytest.mark.parametrize("value_text", COMMA_TYPED_VALUES)
    def test_rejects_the_key_whatever_the_type_of_its_value(
        self, value_text: str
    ) -> None:
        data = jsonl('{"sku": "a", "a,b": ' + value_text + "}")

        message = rejection_message(data)

        assert "a,b" in message

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_raises_instead_of_reporting_empty_evidence_when_it_is_the_only_column(
        self, file_format: JsonFormat
    ) -> None:
        data = encoded(jsonl('{"a,b": 1}'), file_format)

        message = rejection_message(data, file_format)

        assert "a,b" in message

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    @pytest.mark.parametrize(
        "typed_line",
        [
            pytest.param('{"a,b": 0}', id="typed-alone-on-its-line"),
            pytest.param('{"sku": "z", "a,b": 0}', id="typed-beside-another-column"),
        ],
    )
    def test_rejects_the_key_typed_only_on_the_last_of_many_untyped_lines(
        self, typed_line: str, file_format: JsonFormat
    ) -> None:
        lines = ['{"a,b": null}'] * 50 + [typed_line]
        data = encoded(jsonl(*lines), file_format)

        message = rejection_message(data, file_format)

        assert "a,b" in message

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_rejects_the_key_typed_only_on_the_first_of_many_untyped_lines(
        self, file_format: JsonFormat
    ) -> None:
        lines = ['{"a,b": 0}'] + ['{"a,b": []}'] * 50
        data = encoded(jsonl(*lines), file_format)

        message = rejection_message(data, file_format)

        assert "a,b" in message

    @pytest.mark.parametrize(
        ("lines", "typed_spelling", "untyped_spelling"), COMMA_SPELLING_CASES
    )
    def test_names_the_first_typed_spelling_of_the_key(
        self, lines: list[str], typed_spelling: str, untyped_spelling: str
    ) -> None:
        message = rejection_message(jsonl(*lines))

        assert typed_spelling in message
        assert untyped_spelling not in message


class TestUntypedCommaKeys:
    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    @pytest.mark.parametrize("value_text", WITHOUT_TYPE_EVIDENCE)
    def test_contribute_no_column_beside_typed_keys_of_the_same_record(
        self, value_text: str, file_format: JsonFormat
    ) -> None:
        line = '{"sku": "a", "a,b": ' + value_text + ', "quantity": 2}'
        data = encoded(jsonl(line), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result == InspectionResult(
            schema_of(("sku", "string"), ("quantity", "bigint")), RecordCount.exact(1)
        )

    @BOTH_ORDERS
    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    @pytest.mark.parametrize("value_text", WITHOUT_TYPE_EVIDENCE)
    def test_leave_the_rest_of_the_file_inferred_normally_whatever_the_line_order(
        self, value_text: str, file_format: JsonFormat, is_reversed: bool
    ) -> None:
        lines = ordered(['{"a,b": ' + value_text + "}", '{"sku": "a"}'], is_reversed)
        data = encoded(jsonl(*lines), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result == InspectionResult(SKU_SCHEMA, RecordCount.exact(2))

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_give_empty_evidence_when_no_value_of_the_key_is_typed(
        self, file_format: JsonFormat
    ) -> None:
        lines = [f'{{"a,b": {value_text}}}' for value_text in WITHOUT_TYPE_EVIDENCE]
        lines.append('{"A,B": null}')
        data = encoded(jsonl(*lines), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result == InspectionResult.empty(RecordCount.exact(len(lines)))
        assert result.is_empty


class TestCommaKeysWhateverTheOrderOfUntypedValues:
    @pytest.mark.parametrize("lines", COMMA_KEY_LINE_ORDERS)
    def test_rejects_the_key_naming_its_typed_spelling_in_every_line_order(
        self, lines: list[str]
    ) -> None:
        message = rejection_message(jsonl(*lines))

        assert "a,b" in message
        assert "A,B" not in message

    @example(
        [
            ('{"sku": "a"}', '{"A,B": null, "sku": "a"}'),
            ('{"a,b": 1}', '{"a,b": 1}'),
        ]
    )
    @settings(max_examples=150)
    @given(st.lists(comma_record_pairs(), min_size=1, max_size=4))
    def test_never_changes_the_outcome_when_untyped_values_are_inserted_anywhere(
        self, line_pairs: list[PairedText]
    ) -> None:
        original_lines = [original for original, _ in line_pairs]
        extended_lines = [extended for _, extended in line_pairs]

        outcome = outcome_of(extended_lines)

        assert outcome == outcome_of(original_lines)


class TestCommaInNestedFieldNames:
    @pytest.mark.parametrize("container", NESTED_COMMA_CONTAINERS)
    def test_still_rejects_a_typed_field_as_a_type_hive_cannot_represent(
        self, container: Callable[[str], str]
    ) -> None:
        data = jsonl(container('"a,b": 1'))

        message = rejection_message(data)

        assert "'c'" in message
        assert "Hive cannot represent" in message

    @pytest.mark.parametrize(("container", "expected_type"), NULL_ONLY_CONTAINERS)
    def test_still_ignores_a_field_without_type_evidence(
        self, container: Callable[[str], str], expected_type: str
    ) -> None:
        schema = infer(container('"a,b": []'))

        assert schema == schema_of(("c", expected_type))


class TestKeysWithoutCommas:
    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    @pytest.mark.parametrize("name", COMMA_FREE_NAMES)
    def test_stay_columns_of_their_own(
        self, name: str, file_format: JsonFormat
    ) -> None:
        data = encoded(jsonl(json.dumps({"sku": "a", name: 1})), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result.schema == schema_of(("sku", "string"), (name, "bigint"))


DUPLICATE_KEY_CASES = [
    pytest.param(
        ['{"x": 1, "x": []}'],
        [("x", "bigint")],
        id="untyped-array-after-the-typed-value",
    ),
    pytest.param(
        ['{"x": 1, "x": null}'],
        [("x", "bigint")],
        id="untyped-null-after-the-typed-value",
    ),
    pytest.param(
        ['{"x": [], "x": 1}'],
        [("x", "bigint")],
        id="untyped-array-before-the-typed-value",
    ),
    pytest.param(
        ['{"x": null, "x": 1, "x": []}'],
        [("x", "bigint")],
        id="untyped-values-around-the-typed-value",
    ),
    pytest.param(
        ['{"y": [], "x": 1, "y": 2}'],
        [("x", "bigint"), ("y", "bigint")],
        id="untyped-occurrence-does-not-claim-the-position",
    ),
    pytest.param(
        ['{"y": null, "x": 1, "y": null, "z": "s", "y": 2}'],
        [("x", "bigint"), ("z", "string"), ("y", "bigint")],
        id="position-comes-from-the-first-typed-occurrence",
    ),
    pytest.param(
        ['{"x": null, "x": []}'], [], id="untyped-occurrences-only-carry-no-evidence"
    ),
    pytest.param(['{"x": 1, "x": "a"}'], [("x", "string")], id="string-after-integer"),
    pytest.param(['{"x": 1, "x": 2.5}'], [("x", "double")], id="float-after-integer"),
    pytest.param(['{"x": 2.5, "x": 1}'], [("x", "double")], id="integer-after-float"),
    pytest.param(
        ['{"x": "a", "x": 1, "x": true}'],
        [("x", "string")],
        id="three-conflicting-scalars",
    ),
    pytest.param(
        ['{"x": true, "x": 1}'], [("x", "string")], id="integer-after-boolean"
    ),
    pytest.param(
        ['{"x": 9223372036854775808, "x": 1}'],
        [("x", "double")],
        id="integer-beyond-bigint-then-integer",
    ),
    pytest.param(
        ['{"x": [2.5], "x": [1]}'],
        [("x", "array<double>")],
        id="arrays-widen-their-elements",
    ),
    pytest.param(
        ['{"x": {"a": 1}, "x": {"b": 2}}'],
        [("x", "struct<a:bigint,b:bigint>")],
        id="structs-union-their-fields",
    ),
    pytest.param(
        ['{"x": {"a": 1}, "x": {"a": "s"}}'],
        [("x", "struct<a:string>")],
        id="structs-widen-their-shared-fields",
    ),
    pytest.param(
        ['{"x": 1, "x": {"a": 1}}'], [("x", "string")], id="struct-after-integer"
    ),
    pytest.param(
        ['{"A": "s", "a": 2, "A": []}'],
        [("a", "string")],
        id="top-level-names-fold-case-before-merging",
    ),
    pytest.param(
        ['{"B": [], "a": 1, "b": 2, "B": 3}'],
        [("a", "bigint"), ("b", "bigint")],
        id="top-level-position-comes-from-the-first-typed-spelling",
    ),
    pytest.param(
        ['{"a": {"y": [], "x": 1, "y": 2}}'],
        [("a", "struct<x:bigint,y:bigint>")],
        id="struct-field-position",
    ),
    pytest.param(
        ['{"a": {"B": [], "b": 1, "B": 2}}'],
        [("a", "struct<b:bigint>")],
        id="struct-field-spelling-comes-from-the-first-typed-occurrence",
    ),
    pytest.param(
        ['{"a": {"x": 1, "x": []}}'],
        [("a", "struct<x:bigint>")],
        id="struct-field-untyped-after-typed",
    ),
    pytest.param(
        ['{"a": {"x": 2.5, "x": 1}}'],
        [("a", "struct<x:double>")],
        id="struct-field-integer-after-float",
    ),
    pytest.param(
        ['{"a": {"b": {"x": 1, "x": []}}}'],
        [("a", "struct<b:struct<x:bigint>>")],
        id="doubly-nested-struct-field",
    ),
    pytest.param(
        ['{"a": {"x": 1, "x": {"y": 1}}}'],
        [("a", "struct<x:string>")],
        id="struct-field-struct-after-integer",
    ),
    pytest.param(
        ['{"c": {"x-y": null, "x-y": [], "ok": 1}}'],
        [("c", "struct<ok:bigint>")],
        id="unrepresentable-name-with-untyped-occurrences-only",
    ),
    pytest.param(
        ['{"a": [{"y": [], "x": 1, "y": 2}]}'],
        [("a", "array<struct<x:bigint,y:bigint>>")],
        id="array-element-position",
    ),
    pytest.param(
        ['{"a": [{"x": 1, "x": []}, {"y": 1}]}'],
        [("a", "array<struct<x:bigint,y:bigint>>")],
        id="array-element-untyped-after-typed",
    ),
    pytest.param(
        ['{"a": [{"x": 2.5, "x": 1}, {"x": 3}]}'],
        [("a", "array<struct<x:double>>")],
        id="array-element-integer-after-float",
    ),
    pytest.param(
        ['{"a": [{"x": 1, "x": "s"}, {"x": 2.5}]}'],
        [("a", "array<struct<x:string>>")],
        id="array-element-string-after-integer",
    ),
    pytest.param(
        ['{"a": [[{"x": 1, "x": null}]]}'],
        [("a", "array<array<struct<x:bigint>>>")],
        id="nested-array-element",
    ),
]
DUPLICATE_KEY_LINE_CASES = [
    pytest.param(
        ['{"x": 1, "x": []}', '{"x": true}'],
        [("x", "string")],
        id="top-level-column",
    ),
    pytest.param(
        ['{"a": {"x": 1, "x": []}}', '{"a": {"x": "s"}}'],
        [("a", "struct<x:string>")],
        id="struct-field",
    ),
    pytest.param(
        ['{"a": [{"x": 1, "x": null}]}', '{"a": [{"x": "s"}]}'],
        [("a", "array<struct<x:string>>")],
        id="array-element",
    ),
]
UNREPRESENTABLE_DUPLICATE_CASES = [
    pytest.param(
        '{"a": [{"x-y": 1, "x-y": null}]}',
        '{"a": [{"x-y": 1}]}',
        id="array-element-untyped-after-typed",
    ),
    pytest.param(
        '{"a": [{"x-y": null, "x-y": 1}]}',
        '{"a": [{"x-y": 1}]}',
        id="array-element-untyped-before-typed",
    ),
    pytest.param(
        '{"c": {"x-y": 1, "x-y": null, "ok": 1}}',
        '{"c": {"x-y": 1, "ok": 1}}',
        id="struct-field-untyped-after-typed",
    ),
    pytest.param(
        '{"c": {"x-y": [], "x-y": 1, "x-y": null}}',
        '{"c": {"x-y": 1}}',
        id="struct-field-untyped-around-typed",
    ),
    pytest.param(
        '{"item_id": 1, " ": 2, " ": null}',
        '{"item_id": 1, " ": 2}',
        id="blank-top-level-name",
    ),
]
DUPLICATE_KEY_SPELLINGS = ["v", "V"]
ORIGINAL_VALUE_TEXTS = paired_values(2).map(lambda pair: pair[0])
DUPLICATE_ENTRIES = st.lists(
    st.builds(
        entry_text, st.sampled_from(DUPLICATE_KEY_SPELLINGS), ORIGINAL_VALUE_TEXTS
    ),
    min_size=2,
    max_size=4,
)


def in_top_level(entries: str) -> str:
    return "{" + entries + "}"


def schema_or_message_of(lines: list[str]) -> Schema | str:
    outcome = outcome_of(lines)
    if isinstance(outcome, InspectionResult):
        return outcome.schema

    return outcome


def in_struct(entries: str) -> str:
    return '{"s": {' + entries + "}}"


def in_array(entries: str) -> str:
    return '{"s": [{' + entries + "}]}"


def in_nested_arrays(entries: str) -> str:
    return '{"s": [[{' + entries + "}]]}"


DUPLICATE_KEY_CONTAINERS = [
    pytest.param(in_top_level, id="top-level"),
    pytest.param(in_struct, id="struct-field"),
    pytest.param(in_array, id="array-of-structs"),
    pytest.param(in_nested_arrays, id="nested-arrays-of-structs"),
]


class TestDuplicateKeysInOneObject:
    @pytest.mark.parametrize(("lines", "columns"), DUPLICATE_KEY_CASES)
    def test_counts_every_occurrence_of_a_key_and_lets_untyped_ones_carry_no_evidence(
        self, lines: list[str], columns: list[tuple[str, str]]
    ) -> None:
        schema = infer(*lines)

        assert schema == schema_of(*columns)

    @BOTH_ORDERS
    @pytest.mark.parametrize(("lines", "columns"), DUPLICATE_KEY_LINE_CASES)
    def test_merges_the_occurrences_with_the_same_key_on_other_lines(
        self, lines: list[str], columns: list[tuple[str, str]], is_reversed: bool
    ) -> None:
        schema = infer(*ordered(lines, is_reversed))

        assert schema == schema_of(*columns)

    @pytest.mark.parametrize(("duplicated", "single"), UNREPRESENTABLE_DUPLICATE_CASES)
    def test_rejects_a_typed_occurrence_exactly_as_when_the_key_appears_once(
        self, duplicated: str, single: str
    ) -> None:
        message = rejection_message(jsonl(duplicated))

        assert message == rejection_message(jsonl(single))

    @pytest.mark.parametrize("file_format", BOTH_FORMATS)
    def test_infers_the_same_from_a_plain_and_a_gzipped_object(
        self, file_format: JsonFormat
    ) -> None:
        data = encoded(jsonl('{"x": 1, "x": []}', '{"y": "s", "y": null}'), file_format)

        result = inspect_bytes(data, file_format, ROOMY)

        assert result == InspectionResult(
            schema_of(("x", "bigint"), ("y", "string")), RecordCount.exact(2)
        )


class TestDuplicateKeysBehaveLikeSeparateOccurrences:
    @pytest.mark.parametrize("container", DUPLICATE_KEY_CONTAINERS)
    @settings(max_examples=60)
    @given(entries=DUPLICATE_ENTRIES)
    def test_merges_the_occurrences_like_the_same_entries_on_separate_lines(
        self, container: Callable[[str], str], entries: list[str]
    ) -> None:
        duplicated = schema_or_message_of([container(", ".join(entries))])

        separated = schema_or_message_of([container(entry) for entry in entries])

        assert duplicated == separated

    @settings(max_examples=60)
    @given(entries=DUPLICATE_ENTRIES)
    def test_merges_the_occurrences_like_the_same_entries_in_separate_array_elements(
        self, entries: list[str]
    ) -> None:
        duplicated = schema_or_message_of([in_array(", ".join(entries))])

        separated = schema_or_message_of(
            ['{"s": [' + ", ".join(braced([entry]) for entry in entries) + "]}"]
        )

        assert duplicated == separated


TWO_BYTE_HEAD_LIMITS = InspectionLimits(text_head_bytes=2, exact_count_max_bytes=1)
MARKED_TINY_OBJECT_CASES = [
    pytest.param(
        BYTE_ORDER_MARK,
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 2)),
        RecordCount.exact(0),
        id="mark-only-one-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 1)),
        RecordCount.exact(0),
        id="mark-only-two-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"\n",
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 3)),
        RecordCount.exact(0),
        id="mark-and-line-break-one-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"\n",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 2)),
        RecordCount.exact(0),
        id="mark-and-line-break-two-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"{}",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        RecordCount.exact(1),
        id="mark-and-empty-record-two-byte-head",
    ),
]
CUT_BEHIND_MARK_CASES = [
    pytest.param(
        BYTE_ORDER_MARK + b"{}",
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 3)),
        id="one-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"{}\n",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        id="two-byte-head",
    ),
]
TINY_HEAD_LIMITS = [
    pytest.param(SINGLE_BYTE_LIMITS, id="one-byte-head"),
    pytest.param(TWO_BYTE_HEAD_LIMITS, id="two-byte-head"),
]
LONGER_HEAD_LIMITS = [
    pytest.param(
        InspectionLimits(text_head_bytes=head, exact_count_max_bytes=1),
        id=f"{head}-byte-head",
    )
    for head in (3, 4)
]


class TestByteOrderMarkBehindATinyHead:
    @pytest.mark.parametrize(
        ("data", "limits", "expected_reads", "expected_count"), MARKED_TINY_OBJECT_CASES
    )
    def test_reads_the_whole_object_with_one_follow_up_read_when_the_first_read_cuts_the_mark(
        self,
        data: bytes,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
        expected_count: RecordCount,
    ) -> None:
        source = source_of(data)

        result = inspect_source(source, PLAIN, limits)

        assert source.reads == expected_reads
        assert result == InspectionResult.empty(expected_count)

    @pytest.mark.parametrize(
        ("data", "limits", "expected_reads"), CUT_BEHIND_MARK_CASES
    )
    def test_gives_the_text_its_full_allowance_but_reads_no_more_than_the_mark_beyond_it(
        self,
        data: bytes,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
    ) -> None:
        source = source_of(data)

        with pytest.raises(
            InspectionError,
            match=rf"no complete record within {limits.text_head_bytes} text head bytes",
        ):
            inspect_source(source, PLAIN, limits)

        assert source.reads == expected_reads
        assert source.bytes_read == len(BYTE_ORDER_MARK) + limits.text_head_bytes

    @pytest.mark.parametrize("limits", TINY_HEAD_LIMITS)
    def test_reads_an_object_without_a_mark_once(
        self, limits: InspectionLimits
    ) -> None:
        source = source_of(b"{}\n" * 4)

        inspection_outcome(source, PLAIN, limits)

        assert source.reads == (RangeRead(0, limits.text_head_bytes),)

    @pytest.mark.parametrize("limits", LONGER_HEAD_LIMITS)
    def test_still_follows_a_whole_mark_in_a_longer_head_with_one_read(
        self, limits: InspectionLimits
    ) -> None:
        source = source_of(BYTE_ORDER_MARK + b"{}\n" * 4)

        inspection_outcome(source, PLAIN, limits)

        assert source.reads == (
            RangeRead(0, limits.text_head_bytes),
            RangeRead(limits.text_head_bytes, len(BYTE_ORDER_MARK)),
        )


MARKED_GZIP_TEXT = b'{"a":1}\n'.ljust(199)
GZIP_MARK_BUDGET_CASES = [
    pytest.param(b"", 198, RecordCount.unknown(), id="no-mark-budget-one-byte-short"),
    pytest.param(b"", 199, RecordCount.exact(1), id="no-mark-budget-equals-the-text"),
    pytest.param(
        BYTE_ORDER_MARK, 150, RecordCount.unknown(), id="mark-budget-far-short"
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        200,
        RecordCount.unknown(),
        id="mark-budget-equals-the-text-without-the-mark",
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        201,
        RecordCount.unknown(),
        id="mark-budget-one-byte-short",
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        202,
        RecordCount.exact(1),
        id="mark-budget-equals-the-decoded-stream",
    ),
    pytest.param(
        BYTE_ORDER_MARK, 1_000, RecordCount.exact(1), id="mark-budget-far-beyond"
    ),
]


class TestGzipExactCountBudgetIncludesTheMark:
    @pytest.mark.parametrize(
        ("prefix", "exact_count_max_bytes", "expected_count"), GZIP_MARK_BUDGET_CASES
    )
    def test_counts_exactly_only_when_the_decoded_stream_with_its_mark_fits_the_budget(
        self, prefix: bytes, exact_count_max_bytes: int, expected_count: RecordCount
    ) -> None:
        limits = InspectionLimits(
            text_head_bytes=100, exact_count_max_bytes=exact_count_max_bytes
        )
        source = source_of(gzipped(prefix + MARKED_GZIP_TEXT))

        result = inspect_source(source, GZIPPED, limits)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(schema_of(("a", "bigint")), expected_count)


MERGE_FIELD_COUNT = 2_000
MERGE_OCCURRENCE_COUNT = 50_000
MERGE_SECONDS = 2.0


def merge_entry(occurrence: int) -> str:
    field = occurrence % MERGE_FIELD_COUNT
    if occurrence < MERGE_FIELD_COUNT:
        return f'"f{field}": 1'

    return f'"F{field}": 2.5'


def merge_entries() -> list[str]:
    return [merge_entry(occurrence) for occurrence in range(MERGE_OCCURRENCE_COUNT)]


def merged_struct_type() -> str:
    fields = ",".join(f"f{field}:double" for field in range(MERGE_FIELD_COUNT))

    return f"struct<{fields}>"


def inspect_whole_object_timed(data: bytes) -> tuple[InspectionResult, float]:
    limits = InspectionLimits(
        text_head_bytes=len(data), exact_count_max_bytes=len(data)
    )
    started_at = time.perf_counter()
    result = inspect_bytes(data, limits=limits)

    return result, time.perf_counter() - started_at


class TestFieldMergingTakesLinearTime:
    def test_merges_singleton_structs_of_one_array(self) -> None:
        elements = ", ".join(braced([entry]) for entry in merge_entries())
        data = jsonl('{"s": [' + elements + "]}")

        result, elapsed_seconds = inspect_whole_object_timed(data)

        assert result == InspectionResult(
            schema_of(("s", f"array<{merged_struct_type()}>")), RecordCount.exact(1)
        )
        assert elapsed_seconds < MERGE_SECONDS

    def test_merges_singleton_structs_of_arrays_across_lines(self) -> None:
        data = jsonl(*('{"s": [' + braced([entry]) + "]}" for entry in merge_entries()))

        result, elapsed_seconds = inspect_whole_object_timed(data)

        assert result == InspectionResult(
            schema_of(("s", f"array<{merged_struct_type()}>")),
            RecordCount.exact(MERGE_OCCURRENCE_COUNT),
        )
        assert elapsed_seconds < MERGE_SECONDS

    def test_merges_nested_structs_across_lines(self) -> None:
        data = jsonl(*('{"s": ' + braced([entry]) + "}" for entry in merge_entries()))

        result, elapsed_seconds = inspect_whole_object_timed(data)

        assert result == InspectionResult(
            schema_of(("s", merged_struct_type())),
            RecordCount.exact(MERGE_OCCURRENCE_COUNT),
        )
        assert elapsed_seconds < MERGE_SECONDS

    def test_merges_top_level_columns_across_lines(self) -> None:
        data = jsonl(*(braced([entry]) for entry in merge_entries()))

        result, elapsed_seconds = inspect_whole_object_timed(data)

        assert result == InspectionResult(
            schema_of(*((f"f{field}", "double") for field in range(MERGE_FIELD_COUNT))),
            RecordCount.exact(MERGE_OCCURRENCE_COUNT),
        )
        assert elapsed_seconds < MERGE_SECONDS


DEEP_LEVELS = 90
DEEP_FIELD_COUNT = 4_000
TIMED_FIELD_COUNT = 50_000
MAX_DEEP_SLOWDOWN = 2.0
TIMING_RUNS = 2


def plain_seed_entries(_level: int) -> str:
    return '"seed": 1'


def level_seed_entries(level: int) -> str:
    return f'"seed": 1, "level{level}": 1'


def respelled_seed_entries(level: int) -> str:
    spelling = "F0" if level % 2 else "f0"

    return f'"seed": 1, "{spelling}": 2.5'


def retyped_seed_entries(_level: int) -> str:
    return '"seed": 1, "f0": 2.5, "f1": "x"'


def inside_arrays(text: str, depth: int) -> str:
    return "[" * depth + text + "]" * depth


def deep_line(
    field_count: int,
    levels: int,
    seed_entries: Callable[[int], str] = plain_seed_entries,
) -> str:
    nested = braced([f'"f{field}": 1' for field in range(field_count)])
    for level in range(levels):
        seed = inside_arrays(braced([seed_entries(level)]), level)
        nested = f"[{seed}, {nested}]"

    return '{"a": ' + nested + "}"


def numbered_fields(first_field: int) -> list[str]:
    return [f"f{field}:bigint" for field in range(first_field, DEEP_FIELD_COUNT)]


def deep_column_type(fields: list[str]) -> str:
    return "array<" * DEEP_LEVELS + f"struct<{','.join(fields)}>" + ">" * DEEP_LEVELS


def deep_slowdown(flat_data: bytes, deep_data: bytes) -> float:
    return min(
        inspect_whole_object_timed(deep_data)[1]
        / inspect_whole_object_timed(flat_data)[1]
        for _ in range(TIMING_RUNS)
    )


DEEP_TYPE_CASES = [
    pytest.param(
        plain_seed_entries,
        ["seed:bigint", *numbered_fields(0)],
        id="seed-comes-before-the-wide-struct",
    ),
    pytest.param(
        level_seed_entries,
        [
            "seed:bigint",
            *(f"level{level}:bigint" for level in reversed(range(DEEP_LEVELS))),
            *numbered_fields(0),
        ],
        id="fields-follow-their-first-occurrence-through-every-level",
    ),
    pytest.param(
        respelled_seed_entries,
        ["seed:bigint", "F0:double", *numbered_fields(1)],
        id="outermost-spelling-wins",
    ),
    pytest.param(
        retyped_seed_entries,
        ["seed:bigint", "f0:double", "f1:string", *numbered_fields(2)],
        id="types-widen-across-levels",
    ),
]


class TestFieldMergingAtDepth:
    @pytest.mark.parametrize(("seed_entries", "expected_fields"), DEEP_TYPE_CASES)
    def test_keeps_the_first_typed_occurrence_through_every_enclosing_array(
        self, seed_entries: Callable[[int], str], expected_fields: list[str]
    ) -> None:
        data = jsonl(deep_line(DEEP_FIELD_COUNT, DEEP_LEVELS, seed_entries))

        result = inspect_bytes(data, limits=DEEP_LIMITS)

        assert result == InspectionResult(
            schema_of(("a", deep_column_type(expected_fields))), RecordCount.exact(1)
        )

    def test_merges_a_wide_struct_through_many_enclosing_arrays_as_fast_as_flat(
        self,
    ) -> None:
        flat_data = jsonl(deep_line(TIMED_FIELD_COUNT, 0))
        deep_data = jsonl(deep_line(TIMED_FIELD_COUNT, DEEP_LEVELS))

        assert deep_slowdown(flat_data, deep_data) < MAX_DEEP_SLOWDOWN


NOT_A_MARK_CASES = [
    pytest.param(
        b"\xef\xbc\xa1", SINGLE_BYTE_LIMITS, id="fullwidth-letter-one-byte-head"
    ),
    pytest.param(
        b"\xef\xbc\xa1\n", SINGLE_BYTE_LIMITS, id="fullwidth-letter-and-line-break"
    ),
    pytest.param(b"\xef\xbb{", SINGLE_BYTE_LIMITS, id="partial-mark-then-brace"),
    pytest.param(
        b"\xef\xbc\xa1\xff", SINGLE_BYTE_LIMITS, id="invalid-byte-beyond-the-head"
    ),
    pytest.param(b"\xef\xbb\xbe\n", TWO_BYTE_HEAD_LIMITS, id="two-byte-head"),
    pytest.param(
        b"\xef\xbb\xbe\xff\n",
        TWO_BYTE_HEAD_LIMITS,
        id="invalid-byte-beyond-a-two-byte-head",
    ),
]
COMPLETED_MARK_CASES = [
    pytest.param(
        BYTE_ORDER_MARK + b"\xef\xbc\xa1",
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 3)),
        id="cut-letter-behind-the-mark",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"\xc3\xa9\xff",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        id="invalid-byte-beyond-the-follow-up",
    ),
]


class TestFollowUpBytesThatDoNotCompleteTheMark:
    @pytest.mark.parametrize(("data", "limits"), NOT_A_MARK_CASES)
    def test_judges_the_object_by_the_original_head_alone(
        self, data: bytes, limits: InspectionLimits
    ) -> None:
        with pytest.raises(
            InspectionError,
            match=rf"no complete record within {limits.text_head_bytes} text head bytes",
        ):
            inspect_bytes(data, PLAIN, limits)

    @pytest.mark.parametrize(("data", "limits"), NOT_A_MARK_CASES)
    def test_reads_the_head_and_at_most_one_follow_up_within_the_mark_allowance(
        self, data: bytes, limits: InspectionLimits
    ) -> None:
        source = source_of(data)

        inspection_outcome(source, PLAIN, limits)

        assert source.reads[0] == RangeRead(0, limits.text_head_bytes)
        assert len(source.reads) <= 2
        assert source.bytes_read <= min(
            source.size, len(BYTE_ORDER_MARK) + limits.text_head_bytes
        )

    @pytest.mark.parametrize(("data", "limits", "expected_reads"), COMPLETED_MARK_CASES)
    def test_keeps_the_follow_up_that_completes_the_mark(
        self,
        data: bytes,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
    ) -> None:
        source = source_of(data)

        with pytest.raises(
            InspectionError,
            match=rf"no complete record within {limits.text_head_bytes} text head bytes",
        ):
            inspect_source(source, PLAIN, limits)

        assert source.reads == expected_reads


GZIP_WINDOW_HEAD_BYTES = 128
GZIP_WINDOW_LIMITS = InspectionLimits(
    text_head_bytes=GZIP_WINDOW_HEAD_BYTES, exact_count_max_bytes=1
)
INVALID_DEFLATE_BLOCK = b"\x07"
NOT_GZIP_TAIL = b"x" * 200
PAST_THE_HEAD_LENGTHS = [
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 1, id="member-ends-one-byte-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 2, id="member-ends-two-bytes-past-the-head"),
    pytest.param(
        GZIP_WINDOW_HEAD_BYTES + 3, id="member-ends-three-bytes-past-the-head"
    ),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 4, id="member-ends-four-bytes-past-the-head"),
]
CORRUPT_BLOCK_LENGTHS = [
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 2, id="block-ends-two-bytes-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 3, id="block-ends-three-bytes-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 4, id="block-ends-four-bytes-past-the-head"),
]
INSIDE_THE_WINDOW_LENGTHS = [
    pytest.param(100, id="member-ends-inside-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES, id="member-ends-at-the-head"),
]
OVERHANGS_PAST_THE_HEAD = [
    pytest.param(1, id="line-break-one-byte-past-the-head"),
    pytest.param(2, id="line-break-two-bytes-past-the-head"),
    pytest.param(3, id="line-break-three-bytes-past-the-head"),
]


def corrupt_deflate_block_after(member_text: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    deflated = compressor.compress(member_text) + compressor.flush(zlib.Z_SYNC_FLUSH)

    return GZIP_HEADER + deflated + INVALID_DEFLATE_BLOCK + NOT_GZIP_TAIL


def lines_overhanging_the_head(overhang: int) -> bytes:
    second_line = b'{"b": 1}\n'
    first_line_length = GZIP_WINDOW_HEAD_BYTES + overhang - len(second_line)
    first_line = b'{"a": 1}'.ljust(first_line_length - 1) + b"\n"

    return (first_line + second_line).ljust(200, b"\n")


class TestGzipBytesBeyondTheWindowWithoutAMark:
    @pytest.mark.parametrize("text_length", PAST_THE_HEAD_LENGTHS)
    def test_ignores_trailing_garbage_beyond_the_head_window(
        self, text_length: int
    ) -> None:
        source = source_of(gzipped(TYPED_RECORD.ljust(text_length)) + NOT_GZIP_TAIL)

        result = inspect_source(source, GZIPPED, GZIP_WINDOW_LIMITS)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    @pytest.mark.parametrize("text_length", CORRUPT_BLOCK_LENGTHS)
    def test_ignores_a_corrupt_deflate_block_beyond_the_head_window(
        self, text_length: int
    ) -> None:
        source = source_of(corrupt_deflate_block_after(TYPED_RECORD.ljust(text_length)))

        result = inspect_source(source, GZIPPED, GZIP_WINDOW_LIMITS)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    @pytest.mark.parametrize("text_length", INSIDE_THE_WINDOW_LENGTHS)
    def test_still_rejects_trailing_garbage_that_the_head_window_reaches(
        self, text_length: int
    ) -> None:
        data = gzipped(TYPED_RECORD.ljust(text_length)) + NOT_GZIP_TAIL

        with pytest.raises(InspectionError, match="not a valid gzip stream"):
            inspect_bytes(data, GZIPPED, GZIP_WINDOW_LIMITS)

    @pytest.mark.parametrize("overhang", OVERHANGS_PAST_THE_HEAD)
    def test_does_not_complete_a_record_with_bytes_beyond_the_head_window(
        self, overhang: int
    ) -> None:
        text = lines_overhanging_the_head(overhang)
        source = source_of(gzipped(text) + NOT_GZIP_TAIL)

        result = inspect_source(source, GZIPPED, GZIP_WINDOW_LIMITS)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.unknown()
        )

    @pytest.mark.parametrize("text_length", [102, 103, 104])
    def test_cannot_count_a_whole_gzip_object_whose_text_runs_past_the_head(
        self, text_length: int
    ) -> None:
        source = source_of(gzipped(TYPED_RECORD.ljust(text_length)))

        result = inspect_source(source, GZIPPED, MINIMAL_BUDGET)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(ITEM_ID_SCHEMA, RecordCount.unknown())

    @pytest.mark.parametrize("text_length", [GZIP_WINDOW_HEAD_BYTES + 1, 400])
    def test_still_rejects_trailing_garbage_when_the_whole_object_is_read(
        self, text_length: int
    ) -> None:
        source = source_of(gzipped(TYPED_RECORD.ljust(text_length)) + NOT_GZIP_TAIL)
        limits = InspectionLimits(
            text_head_bytes=GZIP_WINDOW_HEAD_BYTES, exact_count_max_bytes=source.size
        )

        with pytest.raises(InspectionError, match="not a valid gzip stream"):
            inspect_source(source, GZIPPED, limits)

        assert source.reads == (RangeRead(0, source.size),)

    def test_still_gives_the_record_behind_a_real_mark_its_full_allowance(self) -> None:
        first_line = b'{"a": 1}'.ljust(GZIP_WINDOW_HEAD_BYTES - 1) + b"\n"
        text = BYTE_ORDER_MARK + first_line.ljust(200, b"\n")
        source = source_of(gzipped(text) + NOT_GZIP_TAIL)

        result = inspect_source(source, GZIPPED, GZIP_WINDOW_LIMITS)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(
            schema_of(("a", "bigint")), RecordCount.unknown()
        )
