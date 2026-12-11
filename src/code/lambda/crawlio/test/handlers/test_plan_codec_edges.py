import json
import time
from collections.abc import Callable, Iterable, Iterator, Sequence

import pytest
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import (
    ReconcileAction,
    ReconcileItem,
    ReconcilePlanError,
)
from crawlio.handlers.plan_codec import PlanCodecError, PlanFile, ReconcilePlanCodec
from hypothesis import given
from hypothesis import strategies as st

type Decoded = tuple[ReconcileItem, ...]
type RuntimeItemFrom = Callable[..., ReconcileItem]

CODEC = ReconcilePlanCodec()
ITEM_FROM: RuntimeItemFrom = CODEC.item_from
INVENTORY = TableRef("example_db", "inventory")
RATES = TableRef("example_db", "rates")
BUCKET = "example-lake"
INVENTORY_LOCATION = S3Location(BUCKET, "lake/inventory/year=2026/month=10/")
RATES_LOCATION = S3Location(BUCKET, "lake/rates/day=2026-10-28/")
LARGE_PLAN_SIZE = 50_000
LARGE_PLAN_SECONDS = 2.0
HUGE_SIZE = 1_000_000
HUGE_TEXT = "x" * HUGE_SIZE
MAXIMUM_MESSAGE_LENGTH = 1_000
PARTITION_ACTIONS = tuple(
    action
    for action in ReconcileAction
    if action is not ReconcileAction.REPORT_VIOLATION
)
REQUIRED_FIELDS = ("database", "table", "values", "action", "location", "apply")


def reconcile_item(
    action: ReconcileAction = ReconcileAction.REGISTER,
    table: TableRef = INVENTORY,
    values: PartitionValues = ("2026", "10"),
    location: S3Location = INVENTORY_LOCATION,
    apply: bool = True,
) -> ReconcileItem:
    return ReconcileItem(
        table=table, values=values, action=action, location=location, apply=apply
    )


REGISTRATION = reconcile_item()
REGISTRATION_JSON = json.dumps(REGISTRATION.to_dict(), separators=(",", ":"))
SAMPLE_ITEMS = (
    reconcile_item(ReconcileAction.REMOVE, RATES, ("2026-10-28",), RATES_LOCATION),
    reconcile_item(ReconcileAction.REGISTER, apply=False),
    reconcile_item(ReconcileAction.MARK_EMPTY, RATES, ("2026-10-27",), RATES_LOCATION),
)


def wire(**changes: object) -> dict[str, object]:
    return {**REGISTRATION.to_dict(), **changes}


def wire_without(field_name: str) -> dict[str, object]:
    return {
        name: value
        for name, value in REGISTRATION.to_dict().items()
        if name != field_name
    }


def json_payload(value: object) -> bytes:
    return json.dumps(value).encode("utf-8")


def plan_with_element_at(index: int, element: object, length: int = 4) -> bytes:
    elements: list[object] = [REGISTRATION.to_dict()] * length
    elements[index] = element

    return json_payload(elements)


def element_text_with(members: str) -> str:
    return f"{REGISTRATION_JSON[:-1]},{members}}}"


def plan_bytes(*element_texts: str) -> bytes:
    return f"[{','.join(element_texts)}]".encode()


def plan_of(items: Iterable[ReconcileItem]) -> bytes:
    return json_payload([item.to_dict() for item in items])


def decode_outcome(payload: bytes) -> Decoded | PlanCodecError:
    try:
        return CODEC.decode(payload)
    except PlanCodecError as error:
        return error


def encode_outcome(items: Iterable[ReconcileItem]) -> PlanFile | PlanCodecError:
    try:
        return CODEC.encode(items)
    except PlanCodecError as error:
        return error


def read_back(payload: bytes) -> Decoded:
    payload.decode("utf-8")

    return CODEC.decode(payload)


def has_visible_text(value: str) -> bool:
    return bool(value.strip())


def large_plan() -> Decoded:
    return tuple(
        reconcile_item(
            PARTITION_ACTIONS[index % len(PARTITION_ACTIONS)],
            values=("2026", str(index)),
            apply=index % 2 == 0,
        )
        for index in range(LARGE_PLAN_SIZE)
    )


def failing_after(
    items: Sequence[ReconcileItem], failure: Exception
) -> Iterator[ReconcileItem]:
    yield from items
    raise failure


class PlannerFailure(RuntimeError):
    pass


NON_STANDARD_LITERALS = {
    "NaN": "NaN",
    "Infinity": "Infinity",
    "negative Infinity": "-Infinity",
    "positive Infinity": "+Infinity",
    "lower case nan": "nan",
    "plus sign": "+1",
    "leading zero": "01",
    "bare fraction": ".5",
    "bare exponent": "1.",
    "hexadecimal": "0x10",
    "Python True": "True",
    "Python None": "None",
    "undefined": "undefined",
    "single quoted text": "'text'",
}
LITERAL_POSITIONS = {
    "extra member": '"extra":{literal}',
    "extra array": '"extra":[1,{literal}]',
    "nested extra object": '"extra":{{"inner":{literal}}}',
}
DUPLICATE_MEMBERS = {
    "action with another value": '"action":"remove"',
    "action with the same value": '"action":"register"',
    "apply": '"apply":false',
    "values": '"values":["x"]',
    "action spelled with an escape": '"\\u0061ction":"remove"',
    "extra member": '"extra":1,"extra":2',
    "nested extra member": '"extra":{"inner":1,"inner":2}',
    "extra member inside an array": '"extra":[{"inner":1,"inner":2}]',
}
DUPLICATE_KEY_NAMES = {
    '"action":"remove"': "action",
    '"extra":{"inner":1,"inner":2}': "inner",
}
SIBLING_OBJECTS_SHARING_KEYS = (
    '"first":{"key":1},"second":{"key":2},"third":[{"key":3}]'
)
RAW_CONTROL_CHARACTERS = ["\t", "\n", "\r", "\x00", "\x08", "\x1f"]
JSON_WHITESPACE = {
    "spaces": b"   ",
    "tab": b"\t",
    "line feed": b"\n",
    "carriage return": b"\r",
    "mixed": b" \t\r\n \n",
}
NON_JSON_WHITESPACE = {
    "vertical tab": b"\x0b",
    "form feed": b"\x0c",
    "non-breaking space": "\u00a0".encode(),
    "line separator": "\u2028".encode(),
    "ideographic space": "\u3000".encode(),
    "NUL": b"\x00",
    "next line": "\x85".encode(),
}
BYTE_ORDER_MARK = b"\xef\xbb\xbf"
TRAILING_DATA = {
    "stray letter": b"x",
    "comma": b",",
    "closing bracket": b"]",
    "second array": b"[]",
    "NUL byte": b"\x00",
    "line comment": b" // note",
    "object": b"\n{}",
    "second plan": plan_of(SAMPLE_ITEMS),
}
FIELD_TYPE_CHANGES = {
    "apply as null": {"apply": None},
    "apply as one": {"apply": 1},
    "apply as zero": {"apply": 0},
    "apply as a float": {"apply": 1.0},
    "apply as true text": {"apply": "true"},
    "apply as false text": {"apply": "false"},
    "apply as an array": {"apply": [True]},
    "apply as an object": {"apply": {}},
    "values holding a number": {"values": ["2026", 10]},
    "values holding null": {"values": ["2026", None]},
    "values holding an array": {"values": [["2026"]]},
    "values holding an object": {"values": [{"year": "2026"}]},
    "values holding a boolean": {"values": [True]},
    "values holding a float": {"values": ["2026", 1.5]},
    "values as null": {"values": None},
    "values as an object": {"values": {"year": "2026"}},
    "database as a number": {"database": 7},
    "table as null": {"table": None},
    "action as a number": {"action": 1},
    "action as null": {"action": None},
    "location as a number": {"location": 5},
    "location as an array": {"location": ["s3://example-lake/"]},
}
NON_MAPPINGS = {
    "none": None,
    "integer": 5,
    "float": 3.5,
    "boolean": True,
    "text": "text",
    "text naming every field": " ".join(REQUIRED_FIELDS),
    "bytes": b"bytes",
    "empty list": [],
    "list naming every field": list(REQUIRED_FIELDS),
    "tuple naming every field": REQUIRED_FIELDS,
    "set naming every field": set(REQUIRED_FIELDS),
    "plain object": object(),
}
LONE_SURROGATES = {
    "high surrogate": "\ud800",
    "low surrogate": "\udfff",
    "surrogate inside text": "a\udc00b",
    "high surrogate before text": "\ud83dx",
    "reversed pair": "\ude42\ud83d",
}
UNUSUAL_CHARACTERS = {
    "line separator": "a\u2028b",
    "paragraph separator": "a\u2029b",
    "delete": "a\x7fb",
    "noncharacter": "a\ufffeb",
    "last noncharacter": "a\uffffb",
    "highest code point": "a\U0010ffffb",
    "next line": "a\x85b",
    "byte order mark": "\ufeffa",
    "control characters": "a\x00\x1fb",
    "astral character": "a\U0001f642b",
}
HUGE_WIRE_ITEMS = {
    "apply as huge text": wire(apply=HUGE_TEXT),
    "unknown action": wire(action=HUGE_TEXT),
    "location that is not an s3 uri": wire(location=HUGE_TEXT),
    "blank database": wire(database=" " * HUGE_SIZE),
    "database with a dot": wire(database="a." + HUGE_TEXT),
    "table that is not text": wire(table=[HUGE_TEXT]),
    "blank partition value": wire(values=["2026", " " * HUGE_SIZE]),
    "partition value with a slash": wire(values=["a/" + HUGE_TEXT]),
    "values that are not all text": wire(values=["2026", HUGE_TEXT, 7]),
    "many values and one that is not text": wire(values=["2026"] * 100_000 + [7]),
    "violation that names huge values": wire(
        action="report_violation", values=[HUGE_TEXT]
    ),
}
HUGE_INVALID_PAYLOADS = {
    "plain text": b"x" * HUGE_SIZE,
    "deeply nested arrays": b"[" * 100_000,
    "trailing data": b"[]" + b"x" * HUGE_SIZE,
    "invalid utf-8": b"\xff" * HUGE_SIZE,
    "unterminated string": b'["' + b"x" * HUGE_SIZE,
    "string": b'"' + b"x" * HUGE_SIZE + b'"',
    "element that is not an object": b'["' + b"x" * HUGE_SIZE + b'"]',
    "integer beyond the digit limit": b"[" + b"9" * HUGE_SIZE + b"]",
    "object key": b'{"' + b"k" * HUGE_SIZE + b'":1}',
}
USABLE_TEXT = st.text(
    alphabet=st.characters(exclude_characters="/", exclude_categories=()),
    min_size=1,
    max_size=8,
).filter(has_visible_text)
ITEMS_WITH_ANY_TEXT = st.builds(
    reconcile_item,
    action=st.sampled_from(PARTITION_ACTIONS),
    values=st.lists(USABLE_TEXT, min_size=1, max_size=3).map(tuple),
    apply=st.booleans(),
)
ITEMS_WITH_PLAIN_TEXT = st.builds(
    reconcile_item,
    action=st.sampled_from(PARTITION_ACTIONS),
    values=st.lists(
        st.text(
            alphabet=st.characters(exclude_characters="/"), min_size=1, max_size=8
        ).filter(has_visible_text),
        min_size=1,
        max_size=3,
    ).map(tuple),
    apply=st.booleans(),
)


class TestStrictJsonOnDecode:
    @pytest.mark.parametrize(
        "position", LITERAL_POSITIONS.values(), ids=LITERAL_POSITIONS.keys()
    )
    @pytest.mark.parametrize(
        "literal", NON_STANDARD_LITERALS.values(), ids=NON_STANDARD_LITERALS.keys()
    )
    def test_rejects_a_literal_that_standard_json_does_not_have(
        self, literal: str, position: str
    ) -> None:
        member = position.format(literal=literal)
        payload = plan_bytes(element_text_with(member))

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize("character", RAW_CONTROL_CHARACTERS, ids=repr)
    def test_rejects_a_raw_control_character_inside_a_string(
        self, character: str
    ) -> None:
        element = REGISTRATION_JSON.replace('"2026"', f'"20{character}26"')

        with pytest.raises(PlanCodecError):
            CODEC.decode(plan_bytes(element))

    def test_rejects_a_trailing_comma_inside_an_element(self) -> None:
        payload = plan_bytes(REGISTRATION_JSON[:-1] + ",}")

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    def test_reports_an_integer_beyond_the_digit_limit_as_a_codec_error(self) -> None:
        payload = plan_bytes(element_text_with('"extra":' + "9" * 5_000))

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    def test_reports_a_deeply_nested_element_as_a_codec_error(self) -> None:
        payload = plan_bytes(element_text_with('"extra":' + "[" * 100_000))

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    def test_ignores_extra_members_of_an_element(self) -> None:
        payload = plan_bytes(element_text_with('"index":3,"extra":{"inner":[1,null]}'))

        decoded = CODEC.decode(payload)

        assert decoded == (REGISTRATION,)


class TestDuplicateKeysOnDecode:
    @pytest.mark.parametrize(
        "member", DUPLICATE_MEMBERS.values(), ids=DUPLICATE_MEMBERS.keys()
    )
    def test_rejects_an_element_that_repeats_a_key(self, member: str) -> None:
        payload = plan_bytes(REGISTRATION_JSON, element_text_with(member))

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        ("member", "key"), DUPLICATE_KEY_NAMES.items(), ids=DUPLICATE_KEY_NAMES.values()
    )
    def test_names_the_key_that_was_repeated(self, member: str, key: str) -> None:
        payload = plan_bytes(element_text_with(member))

        with pytest.raises(PlanCodecError, match=key):
            CODEC.decode(payload)

    def test_accepts_the_same_key_in_different_objects(self) -> None:
        payload = plan_bytes(
            element_text_with(SIBLING_OBJECTS_SHARING_KEYS),
            element_text_with(SIBLING_OBJECTS_SHARING_KEYS),
        )

        decoded = CODEC.decode(payload)

        assert decoded == (REGISTRATION, REGISTRATION)


class TestWhitespaceAndByteOrderMark:
    @pytest.mark.parametrize(
        "padding", JSON_WHITESPACE.values(), ids=JSON_WHITESPACE.keys()
    )
    def test_accepts_json_whitespace_around_the_plan(self, padding: bytes) -> None:
        payload = padding + plan_of(SAMPLE_ITEMS) + padding

        decoded = CODEC.decode(payload)

        assert decoded == SAMPLE_ITEMS

    @pytest.mark.parametrize(
        "padding", JSON_WHITESPACE.values(), ids=JSON_WHITESPACE.keys()
    )
    def test_accepts_an_empty_plan_surrounded_by_whitespace(
        self, padding: bytes
    ) -> None:
        decoded = CODEC.decode(padding + b"[]" + padding)

        assert decoded == ()

    @pytest.mark.parametrize(
        "payload",
        [BYTE_ORDER_MARK + b"[]", BYTE_ORDER_MARK + plan_of(SAMPLE_ITEMS)],
        ids=["empty plan", "plan with items"],
    )
    def test_rejects_a_utf8_byte_order_mark(self, payload: bytes) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    def test_rejects_a_byte_order_mark_inside_the_plan(self) -> None:
        payload = b"[" + BYTE_ORDER_MARK + b"]"

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        "whitespace", NON_JSON_WHITESPACE.values(), ids=NON_JSON_WHITESPACE.keys()
    )
    def test_rejects_whitespace_that_json_does_not_allow_before_the_plan(
        self, whitespace: bytes
    ) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(whitespace + b"[]")

    @pytest.mark.parametrize(
        "whitespace", NON_JSON_WHITESPACE.values(), ids=NON_JSON_WHITESPACE.keys()
    )
    def test_rejects_whitespace_that_json_does_not_allow_after_the_plan(
        self, whitespace: bytes
    ) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(b"[]" + whitespace)


class TestTrailingDataOnDecode:
    @pytest.mark.parametrize(
        "trailing", TRAILING_DATA.values(), ids=TRAILING_DATA.keys()
    )
    def test_rejects_data_after_an_empty_plan(self, trailing: bytes) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(b"[]" + trailing)

    @pytest.mark.parametrize(
        "trailing", TRAILING_DATA.values(), ids=TRAILING_DATA.keys()
    )
    def test_rejects_data_after_a_plan_with_items(self, trailing: bytes) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(plan_of(SAMPLE_ITEMS) + trailing)

    def test_rejects_a_plan_cut_off_after_its_last_item(self) -> None:
        payload = plan_of(SAMPLE_ITEMS)[:-1]

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)


class TestElementFieldTypesOnDecode:
    @pytest.mark.parametrize(
        "changes", FIELD_TYPE_CHANGES.values(), ids=FIELD_TYPE_CHANGES.keys()
    )
    def test_rejects_an_element_whose_field_has_the_wrong_json_type(
        self, changes: dict[str, object]
    ) -> None:
        payload = plan_with_element_at(2, wire(**changes))

        with pytest.raises(PlanCodecError, match=r"\b2\b"):
            CODEC.decode(payload)

    @pytest.mark.parametrize("field_name", REQUIRED_FIELDS)
    def test_rejects_an_element_that_lacks_a_field(self, field_name: str) -> None:
        payload = plan_with_element_at(3, wire_without(field_name))

        with pytest.raises(PlanCodecError, match=r"\b3\b"):
            CODEC.decode(payload)

    def test_names_the_field_that_has_the_wrong_json_type(self) -> None:
        payload = plan_with_element_at(0, wire(apply="true"))

        with pytest.raises(PlanCodecError, match="apply"):
            CODEC.decode(payload)


class TestItemFromNonMapping:
    @pytest.mark.parametrize("value", NON_MAPPINGS.values(), ids=NON_MAPPINGS.keys())
    def test_rejects_a_value_that_is_not_a_mapping(self, value: object) -> None:
        with pytest.raises(PlanCodecError):
            ITEM_FROM(value)


class TestSurrogates:
    @pytest.mark.parametrize(
        "value", LONE_SURROGATES.values(), ids=LONE_SURROGATES.keys()
    )
    def test_never_writes_a_lone_surrogate_partition_value_that_does_not_read_back(
        self, value: str
    ) -> None:
        item = reconcile_item(values=(value,))

        outcome = encode_outcome([item])

        assert isinstance(outcome, PlanCodecError) or read_back(outcome.payload) == (
            item,
        )

    @pytest.mark.parametrize(
        "value", LONE_SURROGATES.values(), ids=LONE_SURROGATES.keys()
    )
    def test_never_writes_a_lone_surrogate_location_that_does_not_read_back(
        self, value: str
    ) -> None:
        item = reconcile_item(location=S3Location(BUCKET, f"lake/{value}/"))

        outcome = encode_outcome([item])

        assert isinstance(outcome, PlanCodecError) or read_back(outcome.payload) == (
            item,
        )

    @given(st.lists(ITEMS_WITH_ANY_TEXT, max_size=4))
    def test_never_writes_text_that_is_not_utf8_or_does_not_read_back(
        self, items: list[ReconcileItem]
    ) -> None:
        outcome = encode_outcome(items)

        assert isinstance(outcome, PlanCodecError) or read_back(outcome.payload) == (
            tuple(items)
        )

    def test_rejects_a_surrogate_written_as_raw_utf8_bytes(self) -> None:
        payload = plan_bytes(REGISTRATION_JSON).replace(b"2026", b"\xed\xa0\x802026")

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        "value", LONE_SURROGATES.values(), ids=LONE_SURROGATES.keys()
    )
    def test_reads_an_escaped_lone_surrogate_or_rejects_it_with_a_codec_error(
        self, value: str
    ) -> None:
        payload = json_payload([wire(values=[value])])

        outcome = decode_outcome(payload)

        assert isinstance(outcome, tuple | PlanCodecError)

    @pytest.mark.parametrize(
        "value", UNUSUAL_CHARACTERS.values(), ids=UNUSUAL_CHARACTERS.keys()
    )
    def test_keeps_unusual_characters_in_partition_values(self, value: str) -> None:
        item = reconcile_item(values=(value,))

        plan = CODEC.encode([item])

        assert read_back(plan.payload) == (item,)


class TestEncodeFailure:
    @pytest.mark.parametrize("delivered", [0, 1, len(SAMPLE_ITEMS)])
    @pytest.mark.parametrize(
        "failure", [PlannerFailure("boom"), ReconcilePlanError("bad item")], ids=repr
    )
    def test_propagates_the_error_of_an_iterator_that_fails_midway(
        self, delivered: int, failure: Exception
    ) -> None:
        items = failing_after(SAMPLE_ITEMS[:delivered], failure)

        with pytest.raises(type(failure)) as raised:
            CODEC.encode(items)

        assert raised.value is failure


class TestLargePlans:
    def test_round_trips_fifty_thousand_items(self) -> None:
        items = large_plan()

        plan = CODEC.encode(items)

        assert plan.item_count == LARGE_PLAN_SIZE
        assert CODEC.decode(plan.payload) == items

    def test_writes_fifty_thousand_items_within_two_seconds(self) -> None:
        items = large_plan()
        started = time.perf_counter()

        CODEC.encode(items)

        assert time.perf_counter() - started < LARGE_PLAN_SECONDS

    def test_reads_fifty_thousand_items_within_two_seconds(self) -> None:
        payload = CODEC.encode(large_plan()).payload
        started = time.perf_counter()

        CODEC.decode(payload)

        assert time.perf_counter() - started < LARGE_PLAN_SECONDS


class TestBoundedErrorMessages:
    @pytest.mark.parametrize(
        "payload", HUGE_INVALID_PAYLOADS.values(), ids=HUGE_INVALID_PAYLOADS.keys()
    )
    def test_does_not_echo_a_huge_invalid_payload(self, payload: bytes) -> None:
        with pytest.raises(PlanCodecError) as raised:
            CODEC.decode(payload)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH

    @pytest.mark.parametrize(
        "wire_item", HUGE_WIRE_ITEMS.values(), ids=HUGE_WIRE_ITEMS.keys()
    )
    def test_does_not_echo_a_huge_field_of_a_plan_element(
        self, wire_item: dict[str, object]
    ) -> None:
        payload = plan_with_element_at(1, wire_item)

        with pytest.raises(PlanCodecError, match=r"\b1\b") as raised:
            CODEC.decode(payload)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH

    @pytest.mark.parametrize(
        "wire_item", HUGE_WIRE_ITEMS.values(), ids=HUGE_WIRE_ITEMS.keys()
    )
    def test_does_not_echo_a_huge_field_of_a_distributed_map_item(
        self, wire_item: dict[str, object]
    ) -> None:
        with pytest.raises(PlanCodecError) as raised:
            CODEC.item_from(wire_item)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH


class TestCanonicalForm:
    @given(st.lists(ITEMS_WITH_PLAIN_TEXT, max_size=6))
    def test_writes_the_same_bytes_again_for_what_it_read(
        self, items: list[ReconcileItem]
    ) -> None:
        payload = CODEC.encode(items).payload

        rewritten = CODEC.encode(CODEC.decode(payload)).payload

        assert rewritten == payload

    def test_drops_extra_members_when_it_writes_what_it_read(self) -> None:
        payload = plan_bytes(element_text_with('"index":3'))

        rewritten = CODEC.encode(CODEC.decode(payload)).payload

        assert rewritten == plan_bytes(REGISTRATION_JSON)
