import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import FrozenInstanceError
from types import MappingProxyType

import pytest
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.handlers.plan_codec import PlanCodecError, PlanFile, ReconcilePlanCodec
from hypothesis import given
from hypothesis import strategies as st

type ItemSource = Callable[[Sequence[ReconcileItem]], Iterable[ReconcileItem]]
type Decoded = tuple[ReconcileItem, ...]

CODEC = ReconcilePlanCodec()
INVENTORY = TableRef("example_db", "inventory")
RATES = TableRef("example_db", "rates")
CUSTOMERS = TableRef("example_db", "customers")
BUCKET = "example-lake"
INVENTORY_LOCATION = S3Location(BUCKET, "lake/inventory/year=2026/month=10/")
RATES_LOCATION = S3Location(BUCKET, "lake/rates/day=2026-10-28/")
CUSTOMERS_LOCATION = S3Location(BUCKET, "lake/customers/stray/")
BUCKET_ROOT = S3Location(BUCKET, "")
NON_ASCII_VALUES = ("münchen", "日本語", "🙂")
NON_ASCII_LOCATION = S3Location(BUCKET, "lake/ünï/")
AWKWARD_JSON_VALUES = ['say "hi"', "back\\slash", "line\nbreak", "tab\there", "\x00"]
ITEM_SOURCES: dict[str, ItemSource] = {
    "list": list,
    "tuple": tuple,
    "generator": lambda items: (item for item in items),
    "iterator": iter,
}
ALL_BUT_VIOLATIONS = tuple(
    action
    for action in ReconcileAction
    if action is not ReconcileAction.REPORT_VIOLATION
)
INVALID_UTF8_PAYLOADS = {
    "stray continuation byte": b"\xff\xfe",
    "latin-1 text": '["caf\xe9"]'.encode("latin-1"),
    "utf-16 empty plan": "[]".encode("utf-16"),
    "utf-16 plan with an entry": '[{"apply": true}]'.encode("utf-16"),
    "truncated multibyte character": '["é"]'.encode()[:-3],
}
NOT_JSON_PAYLOADS = {
    "empty": b"",
    "blank": b"  \n",
    "plain text": b"not json",
    "unclosed array": b"[",
    "unclosed object in an array": b'[{"database": ',
    "trailing comma": b"[1,]",
    "two arrays": b"[] []",
    "single quotes": b"['single']",
}
NOT_AN_ARRAY_PAYLOADS = {
    "empty object": b"{}",
    "string": b'"[]"',
    "integer": b"7",
    "float": b"0.5",
    "null": b"null",
    "boolean": b"true",
}
NON_OBJECT_ELEMENTS = {
    "text": "stray",
    "integer": 7,
    "float": 3.5,
    "null": None,
    "boolean": True,
    "array": [],
    "array of an item": [{"apply": True}],
}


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
SAMPLE_ITEMS = (
    reconcile_item(ReconcileAction.REMOVE, RATES, ("2026-10-28",), RATES_LOCATION),
    reconcile_item(ReconcileAction.REGISTER, apply=False),
    reconcile_item(ReconcileAction.REPORT_VIOLATION, CUSTOMERS, (), CUSTOMERS_LOCATION),
    reconcile_item(ReconcileAction.MARK_EMPTY, RATES, ("2026-10-27",), RATES_LOCATION),
    reconcile_item(ReconcileAction.REPORT_VIOLATION, INVENTORY, (), BUCKET_ROOT, False),
)
ONE_ITEM_PER_ACTION = tuple(
    reconcile_item(
        action,
        values=() if action is ReconcileAction.REPORT_VIOLATION else ("2026", "10"),
    )
    for action in ReconcileAction
)


def wire_form(item: ReconcileItem) -> dict[str, object]:
    return item.to_dict()


def wire(**changes: object) -> dict[str, object]:
    return {**wire_form(REGISTRATION), **changes}


def wire_without(field_name: str) -> dict[str, object]:
    return {
        name: value
        for name, value in wire_form(REGISTRATION).items()
        if name != field_name
    }


def json_payload(value: object) -> bytes:
    return json.dumps(value).encode("utf-8")


def plan_payload(items: Iterable[ReconcileItem]) -> bytes:
    return json_payload([wire_form(item) for item in items])


def payload_with_element_at(index: int, element: object, length: int = 5) -> bytes:
    elements: list[object] = [wire_form(REGISTRATION)] * length
    elements[index] = element

    return json_payload(elements)


def decode_outcome(payload: bytes) -> Decoded | PlanCodecError:
    try:
        return CODEC.decode(payload)
    except PlanCodecError as error:
        return error


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


class IterationCountingItems:
    def __init__(self, items: Sequence[ReconcileItem]) -> None:
        self.items = items
        self.iterations = 0

    def __iter__(self) -> Iterator[ReconcileItem]:
        self.iterations += 1

        return iter(self.items)


REJECTED_WIRE_ITEMS = {
    "missing action": wire_without("action"),
    "missing database": wire_without("database"),
    "missing location": wire_without("location"),
    "unknown action": wire(action="bogus"),
    "apply as text": wire(apply="true"),
    "apply as number": wire(apply=0),
    "location that is not an s3 uri": wire(location="not-a-uri"),
    "registration without values": wire(values=[]),
    "violation that names values": wire(action="report_violation"),
    "blank value": wire(values=["2026", "  "]),
    "value with a slash": wire(values=["2026", "a/b"]),
    "values as text": wire(values="2026"),
    "table name with a dot": wire(table="in.ventory"),
    "blank database": wire(database=" "),
    "no fields at all": {},
}
IDENTIFIER = st.from_regex(r"[a-z0-9_]{1,20}", fullmatch=True)
BUCKETS = st.sampled_from([BUCKET, "example-archive", "plan-1"])
PREFIX = st.from_regex(r"([a-z0-9_=]{1,8}/){0,4}", fullmatch=True)
TABLES = st.builds(TableRef, IDENTIFIER, IDENTIFIER)
LOCATIONS = st.builds(S3Location, BUCKETS, PREFIX)


def is_usable_partition_value(value: str) -> bool:
    return bool(value.strip())


UNICODE_PARTITION_VALUES = st.text(
    alphabet=st.characters(exclude_characters="/"), min_size=1, max_size=12
).filter(is_usable_partition_value)
PARTITION_ITEMS = st.builds(
    ReconcileItem,
    table=TABLES,
    values=st.lists(UNICODE_PARTITION_VALUES, min_size=1, max_size=4).map(tuple),
    action=st.sampled_from(ALL_BUT_VIOLATIONS),
    location=LOCATIONS,
    apply=st.booleans(),
)
VIOLATION_ITEMS = st.builds(
    ReconcileItem,
    table=TABLES,
    values=st.just(()),
    action=st.just(ReconcileAction.REPORT_VIOLATION),
    location=LOCATIONS,
    apply=st.booleans(),
)
ITEMS = st.one_of(PARTITION_ITEMS, VIOLATION_ITEMS)
JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers(-(10**9), 10**9) | st.text(),
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.text(), children, max_size=3)
    ),
    max_leaves=6,
)
VALID_OR_ARBITRARY_ELEMENTS = st.lists(
    st.one_of(ITEMS.map(wire_form), JSON_VALUES), max_size=6
)


class TestPlanFile:
    def test_equals_a_plan_file_with_the_same_payload_and_count(self) -> None:
        plan = CODEC.encode(())

        assert plan == PlanFile(b"[]", 0)

    @pytest.mark.parametrize("field_name", ["payload", "item_count"])
    def test_cannot_be_modified(self, field_name: str) -> None:
        plan = CODEC.encode((REGISTRATION,))

        with pytest.raises(FrozenInstanceError):
            assign(plan, field_name, None)


class TestReconcilePlanCodecEncode:
    @pytest.mark.parametrize(
        "make_source", ITEM_SOURCES.values(), ids=ITEM_SOURCES.keys()
    )
    def test_writes_the_wire_form_of_every_item_in_iteration_order(
        self, make_source: ItemSource
    ) -> None:
        plan = CODEC.encode(make_source(SAMPLE_ITEMS))

        assert json.loads(plan.payload.decode("utf-8")) == [
            item.to_dict() for item in SAMPLE_ITEMS
        ]

    @pytest.mark.parametrize(
        "make_source", ITEM_SOURCES.values(), ids=ITEM_SOURCES.keys()
    )
    def test_counts_the_items_it_wrote(self, make_source: ItemSource) -> None:
        plan = CODEC.encode(make_source(SAMPLE_ITEMS))

        assert plan.item_count == len(SAMPLE_ITEMS)

    def test_writes_compact_json(self) -> None:
        plan = CODEC.encode(SAMPLE_ITEMS)

        assert plan.payload == json.dumps(
            [item.to_dict() for item in SAMPLE_ITEMS], separators=(",", ":")
        ).encode("utf-8")

    @pytest.mark.parametrize(
        "make_source", ITEM_SOURCES.values(), ids=ITEM_SOURCES.keys()
    )
    def test_writes_an_empty_array_when_there_are_no_items(
        self, make_source: ItemSource
    ) -> None:
        plan = CODEC.encode(make_source(()))

        assert plan == PlanFile(b"[]", 0)

    def test_consumes_the_items_exactly_once(self) -> None:
        items = IterationCountingItems(SAMPLE_ITEMS)

        plan = CODEC.encode(items)

        assert items.iterations == 1
        assert plan.item_count == len(SAMPLE_ITEMS)
        assert json.loads(plan.payload) == [item.to_dict() for item in SAMPLE_ITEMS]

    def test_keeps_repeated_items_as_given(self) -> None:
        plan = CODEC.encode([REGISTRATION, REGISTRATION])

        assert plan.item_count == 2
        assert json.loads(plan.payload) == [REGISTRATION.to_dict()] * 2

    def test_keeps_non_ascii_partition_values(self) -> None:
        item = reconcile_item(values=NON_ASCII_VALUES, location=NON_ASCII_LOCATION)

        plan = CODEC.encode([item])

        assert json.loads(plan.payload.decode("utf-8")) == [item.to_dict()]

    @pytest.mark.parametrize("value", AWKWARD_JSON_VALUES)
    def test_keeps_partition_values_that_json_must_escape(self, value: str) -> None:
        item = reconcile_item(values=(value,))

        plan = CODEC.encode([item])

        assert json.loads(plan.payload.decode("utf-8")) == [item.to_dict()]

    @given(st.lists(ITEMS, max_size=8))
    def test_writes_exactly_the_wire_form_of_whatever_items_it_is_given(
        self, items: list[ReconcileItem]
    ) -> None:
        plan = CODEC.encode(items)

        assert json.loads(plan.payload.decode("utf-8")) == [
            item.to_dict() for item in items
        ]


class TestReconcilePlanCodecDecode:
    def test_reads_back_every_kind_of_item_it_wrote(self) -> None:
        plan = CODEC.encode(ONE_ITEM_PER_ACTION)

        decoded = CODEC.decode(plan.payload)

        assert decoded == ONE_ITEM_PER_ACTION

    def test_returns_the_items_in_the_order_of_the_plan(self) -> None:
        payload = plan_payload(SAMPLE_ITEMS)

        decoded = CODEC.decode(payload)

        assert decoded == SAMPLE_ITEMS

    def test_reads_back_both_apply_flags(self) -> None:
        planned = (reconcile_item(apply=True), reconcile_item(apply=False))

        decoded = CODEC.decode(CODEC.encode(planned).payload)

        assert [item.apply for item in decoded] == [True, False]

    def test_reads_an_empty_array_as_no_items(self) -> None:
        decoded = CODEC.decode(b"[]")

        assert decoded == ()

    def test_reads_non_ascii_partition_values_back_unchanged(self) -> None:
        item = reconcile_item(values=NON_ASCII_VALUES, location=NON_ASCII_LOCATION)

        decoded = CODEC.decode(CODEC.encode([item]).payload)

        assert decoded == (item,)

    @pytest.mark.parametrize("ensure_ascii", [True, False])
    def test_reads_non_ascii_text_however_the_json_was_written(
        self, ensure_ascii: bool
    ) -> None:
        item = reconcile_item(values=NON_ASCII_VALUES, location=NON_ASCII_LOCATION)
        payload = json.dumps([item.to_dict()], ensure_ascii=ensure_ascii).encode()

        decoded = CODEC.decode(payload)

        assert decoded == (item,)

    def test_reads_json_with_whitespace_between_its_tokens(self) -> None:
        payload = json.dumps([item.to_dict() for item in SAMPLE_ITEMS], indent=2)

        decoded = CODEC.decode(payload.encode("utf-8"))

        assert decoded == SAMPLE_ITEMS

    def test_reports_a_failure_as_a_value_error(self) -> None:
        with pytest.raises(ValueError):
            CODEC.decode(b"not json")

    @pytest.mark.parametrize(
        "payload", INVALID_UTF8_PAYLOADS.values(), ids=INVALID_UTF8_PAYLOADS.keys()
    )
    def test_rejects_a_payload_that_is_not_utf8(self, payload: bytes) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        "payload", NOT_JSON_PAYLOADS.values(), ids=NOT_JSON_PAYLOADS.keys()
    )
    def test_rejects_a_payload_that_is_not_json(self, payload: bytes) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        "payload", NOT_AN_ARRAY_PAYLOADS.values(), ids=NOT_AN_ARRAY_PAYLOADS.keys()
    )
    def test_rejects_json_that_is_not_an_array(self, payload: bytes) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    def test_rejects_a_single_item_that_is_not_wrapped_in_an_array(self) -> None:
        payload = json_payload(wire_form(REGISTRATION))

        with pytest.raises(PlanCodecError):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        "element", NON_OBJECT_ELEMENTS.values(), ids=NON_OBJECT_ELEMENTS.keys()
    )
    def test_rejects_an_element_that_is_not_an_object(self, element: object) -> None:
        payload = payload_with_element_at(2, element)

        with pytest.raises(PlanCodecError, match=r"\b2\b"):
            CODEC.decode(payload)

    @pytest.mark.parametrize(
        "wire_item", REJECTED_WIRE_ITEMS.values(), ids=REJECTED_WIRE_ITEMS.keys()
    )
    def test_rejects_an_element_that_is_not_a_valid_item(
        self, wire_item: dict[str, object]
    ) -> None:
        payload = payload_with_element_at(1, wire_item)

        with pytest.raises(PlanCodecError, match=r"\b1\b"):
            CODEC.decode(payload)

    @pytest.mark.parametrize("failing_index", range(5))
    @pytest.mark.parametrize("element", ["stray", wire(action="bogus")])
    def test_names_the_index_of_the_element_that_failed(
        self, failing_index: int, element: object
    ) -> None:
        payload = payload_with_element_at(failing_index, element)

        with pytest.raises(PlanCodecError, match=rf"\b{failing_index}\b"):
            CODEC.decode(payload)

    @given(st.lists(ITEMS, max_size=8))
    def test_reads_back_whatever_items_it_wrote(
        self, items: list[ReconcileItem]
    ) -> None:
        plan = CODEC.encode(items)

        decoded = CODEC.decode(plan.payload)

        assert decoded == tuple(items)
        assert plan.item_count == len(items)

    @given(st.binary(max_size=64))
    def test_fails_with_nothing_but_a_codec_error_whatever_the_bytes(
        self, payload: bytes
    ) -> None:
        outcome = decode_outcome(payload)

        assert isinstance(outcome, tuple | PlanCodecError)

    @given(VALID_OR_ARBITRARY_ELEMENTS)
    def test_fails_with_nothing_but_a_codec_error_whatever_the_elements(
        self, elements: list[object]
    ) -> None:
        outcome = decode_outcome(json_payload(elements))

        assert isinstance(outcome, tuple | PlanCodecError)


class TestReconcilePlanCodecItemFrom:
    @pytest.mark.parametrize("item", ONE_ITEM_PER_ACTION, ids=lambda item: item.action)
    def test_builds_the_item_from_its_wire_form(self, item: ReconcileItem) -> None:
        built = CODEC.item_from(item.to_dict())

        assert built == item

    def test_builds_an_item_from_any_mapping(self) -> None:
        mapping = MappingProxyType(wire_form(REGISTRATION))

        built = CODEC.item_from(mapping)

        assert built == REGISTRATION

    def test_ignores_keys_that_are_not_part_of_the_item(self) -> None:
        mapping = wire(index=3, bucket=BUCKET, nested={"inner": [1, 2]})

        built = CODEC.item_from(mapping)

        assert built == REGISTRATION

    def test_keeps_non_ascii_partition_values(self) -> None:
        item = reconcile_item(values=NON_ASCII_VALUES, location=NON_ASCII_LOCATION)

        built = CODEC.item_from(item.to_dict())

        assert built == item

    @pytest.mark.parametrize(
        "wire_item", REJECTED_WIRE_ITEMS.values(), ids=REJECTED_WIRE_ITEMS.keys()
    )
    def test_rejects_a_mapping_that_is_not_a_valid_item(
        self, wire_item: dict[str, object]
    ) -> None:
        with pytest.raises(PlanCodecError):
            CODEC.item_from(wire_item)

    @given(ITEMS)
    def test_builds_whatever_item_it_is_given_the_wire_form_of(
        self, item: ReconcileItem
    ) -> None:
        built = CODEC.item_from(item.to_dict())

        assert built == item
