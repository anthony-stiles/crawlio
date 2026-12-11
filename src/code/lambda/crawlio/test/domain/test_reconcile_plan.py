import json
from contextlib import suppress
from dataclasses import FrozenInstanceError

import pytest
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import (
    RESERVED_BUCKET_PREFIXES,
    RESERVED_BUCKET_SUFFIXES,
    S3Location,
)
from crawlio.domain.reconcile_plan import (
    ReconcileAction,
    ReconcileItem,
    ReconcilePlanError,
)
from hypothesis import given
from hypothesis import strategies as st

INVENTORY = TableRef("example_db", "inventory")
PARTITION_URI = "s3://example-lake/lake/inventory/year=2026/month=10/"
PARTITION_LOCATION = S3Location("example-lake", "lake/inventory/year=2026/month=10/")
STRAY_LOCATION = S3Location("example-lake", "lake/inventory/stray/")
PLAN_FILE_ENTRY = (
    '{"database": "example_db", "table": "inventory", "values": ["2026", "10"], '
    '"action": "register", '
    '"location": "s3://example-lake/lake/inventory/year=2026/month=10/", '
    '"apply": true}'
)
ACTIONS_WITH_PARTITION_VALUES = [
    ReconcileAction.REGISTER,
    ReconcileAction.MARK_EMPTY,
    ReconcileAction.REMOVE,
]


def has_no_reserved_affix(bucket: str) -> bool:
    return not bucket.startswith(RESERVED_BUCKET_PREFIXES) and not bucket.endswith(
        RESERVED_BUCKET_SUFFIXES
    )


IDENTIFIER = st.from_regex(r"[a-z0-9_]{1,20}", fullmatch=True)
PARTITION_VALUE = st.from_regex(r"[0-9]{1,4}", fullmatch=True)
BUCKET_NAME = st.from_regex(r"[a-z0-9][a-z0-9-]{1,18}[a-z0-9]", fullmatch=True).filter(
    has_no_reserved_affix
)
PREFIX = st.from_regex(r"([a-z0-9_=]{1,8}/){0,4}", fullmatch=True)
TABLES = st.builds(TableRef, IDENTIFIER, IDENTIFIER)
LOCATIONS = st.builds(S3Location, BUCKET_NAME, PREFIX)
PARTITION_ITEMS = st.builds(
    ReconcileItem,
    table=TABLES,
    values=st.lists(PARTITION_VALUE, min_size=1, max_size=4).map(tuple),
    action=st.sampled_from(ACTIONS_WITH_PARTITION_VALUES),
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
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.text(), children, max_size=3)
    ),
    max_leaves=6,
)
VALID_OR_ARBITRARY_PAYLOADS = st.fixed_dictionaries(
    {
        "database": st.one_of(IDENTIFIER, JSON_VALUES),
        "table": st.one_of(IDENTIFIER, JSON_VALUES),
        "values": st.one_of(st.lists(PARTITION_VALUE, max_size=3), JSON_VALUES),
        "action": st.one_of(
            st.sampled_from([action.value for action in ReconcileAction]),
            JSON_VALUES,
        ),
        "location": st.one_of(
            LOCATIONS.map(lambda location: location.uri), JSON_VALUES
        ),
        "apply": st.one_of(st.booleans(), JSON_VALUES),
    }
)


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def reconcile_item(
    action: ReconcileAction = ReconcileAction.REGISTER,
    values: PartitionValues = ("2026", "10"),
    location: S3Location = PARTITION_LOCATION,
    apply: bool = True,
) -> ReconcileItem:
    return ReconcileItem(
        table=INVENTORY,
        values=values,
        action=action,
        location=location,
        apply=apply,
    )


def registration_payload() -> dict[str, object]:
    return {
        "database": "example_db",
        "table": "inventory",
        "values": ["2026", "10"],
        "action": "register",
        "location": PARTITION_URI,
        "apply": True,
    }


def payload_with(**overrides: object) -> dict[str, object]:
    return {**registration_payload(), **overrides}


def payload_without(field_name: str) -> dict[str, object]:
    payload = registration_payload()
    del payload[field_name]

    return payload


ITEMS_WITH_PAYLOADS = [
    pytest.param(reconcile_item(), registration_payload(), id="register"),
    pytest.param(
        reconcile_item(ReconcileAction.MARK_EMPTY),
        payload_with(action="mark_empty"),
        id="mark-empty",
    ),
    pytest.param(
        reconcile_item(ReconcileAction.REMOVE),
        payload_with(action="remove"),
        id="remove",
    ),
    pytest.param(
        reconcile_item(ReconcileAction.REPORT_VIOLATION, (), STRAY_LOCATION),
        payload_with(
            action="report_violation",
            values=[],
            location="s3://example-lake/lake/inventory/stray/",
        ),
        id="report-violation",
    ),
    pytest.param(reconcile_item(apply=False), payload_with(apply=False), id="dry-run"),
]
MALFORMED_FIELDS = [
    pytest.param("database", 5, id="database-not-text"),
    pytest.param("database", "", id="blank-database"),
    pytest.param("table", 5, id="table-not-text"),
    pytest.param("table", " ", id="blank-table"),
    pytest.param("values", "2026", id="values-not-a-list"),
    pytest.param("values", None, id="values-null"),
    pytest.param("values", [2026], id="value-not-text"),
    pytest.param("values", ["2026", None], id="null-among-values"),
    pytest.param("action", "delete", id="unknown-action"),
    pytest.param("action", 5, id="action-not-text"),
    pytest.param("location", 5, id="location-not-text"),
    pytest.param("location", "lake/inventory/", id="location-not-an-s3-uri"),
    pytest.param("location", "s3://", id="location-without-bucket"),
    pytest.param("apply", "true", id="apply-text"),
    pytest.param("apply", None, id="apply-null"),
    pytest.param("apply", 1, id="apply-one"),
    pytest.param("apply", 0, id="apply-zero"),
]
INCONSISTENT_ACTIONS_AND_VALUES = [
    pytest.param("report_violation", ["2026", "10"], id="violation-with-values"),
    pytest.param("register", [], id="register-without-values"),
    pytest.param("mark_empty", [], id="mark-empty-without-values"),
    pytest.param("remove", [], id="remove-without-values"),
]
UNUSABLE_PARTITION_VALUES = [
    pytest.param(("",), id="empty"),
    pytest.param(("  ",), id="whitespace-only"),
    pytest.param(("2026/10",), id="containing-a-slash"),
    pytest.param(("2026", ""), id="empty-among-values"),
    pytest.param(("2026", "  "), id="whitespace-only-among-values"),
    pytest.param(("2026", "1/0"), id="containing-a-slash-among-values"),
    pytest.param(("\t\n",), id="tabs-and-newlines-only"),
    pytest.param(("/",), id="a-lone-slash"),
    pytest.param(("/2026",), id="starting-with-a-slash"),
    pytest.param(("2026/",), id="ending-with-a-slash"),
]
PADDED_PARTITION_VALUES = (" 2026", "10 ")


class TestReconcileAction:
    def test_members_serialise_to_their_wire_text(self) -> None:
        assert {action.name: str(action) for action in ReconcileAction} == {
            "REGISTER": "register",
            "MARK_EMPTY": "mark_empty",
            "REMOVE": "remove",
            "REPORT_VIOLATION": "report_violation",
        }


class TestReconcileItem:
    def test_exposes_every_field(self) -> None:
        item = ReconcileItem(
            table=INVENTORY,
            values=("2026", "10"),
            action=ReconcileAction.REGISTER,
            location=PARTITION_LOCATION,
            apply=False,
        )

        assert item.table == INVENTORY
        assert item.values == ("2026", "10")
        assert item.action is ReconcileAction.REGISTER
        assert item.location == PARTITION_LOCATION
        assert item.apply is False

    @pytest.mark.parametrize("action", ACTIONS_WITH_PARTITION_VALUES)
    def test_accepts_partition_values_for_every_action_about_a_partition(
        self, action: ReconcileAction
    ) -> None:
        assert reconcile_item(action, ("2026", "10")).values == ("2026", "10")

    def test_accepts_a_violation_without_partition_values(self) -> None:
        item = reconcile_item(ReconcileAction.REPORT_VIOLATION, (), STRAY_LOCATION)

        assert item.values == ()

    @pytest.mark.parametrize("values", [("2026",), ("2026", "10")])
    def test_rejects_a_violation_that_names_partition_values(
        self, values: PartitionValues
    ) -> None:
        with pytest.raises(ReconcilePlanError):
            reconcile_item(ReconcileAction.REPORT_VIOLATION, values)

    @pytest.mark.parametrize("action", ACTIONS_WITH_PARTITION_VALUES)
    def test_rejects_an_action_about_a_partition_without_values(
        self, action: ReconcileAction
    ) -> None:
        with pytest.raises(ReconcilePlanError):
            reconcile_item(action, ())

    @pytest.mark.parametrize("values", UNUSABLE_PARTITION_VALUES)
    def test_rejects_values_that_cannot_name_a_partition(
        self, values: PartitionValues
    ) -> None:
        with pytest.raises(ReconcilePlanError):
            reconcile_item(values=values)


class TestReconcileItemToDict:
    @pytest.mark.parametrize(("item", "payload"), ITEMS_WITH_PAYLOADS)
    def test_serialises_to_exactly_the_wire_fields(
        self, item: ReconcileItem, payload: dict[str, object]
    ) -> None:
        assert item.to_dict() == payload

    @pytest.mark.parametrize(("item", "_payload"), ITEMS_WITH_PAYLOADS)
    def test_serialises_to_json_that_reads_back_unchanged(
        self, item: ReconcileItem, _payload: dict[str, object]
    ) -> None:
        data = item.to_dict()

        assert json.loads(json.dumps(data)) == data


class TestReconcileItemFromDict:
    @pytest.mark.parametrize(("item", "payload"), ITEMS_WITH_PAYLOADS)
    def test_rebuilds_the_item_from_its_wire_fields(
        self, item: ReconcileItem, payload: dict[str, object]
    ) -> None:
        assert ReconcileItem.from_dict(payload) == item

    def test_reads_an_entry_of_the_plan_file(self) -> None:
        entry: dict[str, object] = json.loads(PLAN_FILE_ENTRY)

        assert ReconcileItem.from_dict(entry) == reconcile_item()

    def test_ignores_fields_it_does_not_know(self) -> None:
        payload = payload_with(reason="stray partition", priority=3)

        assert ReconcileItem.from_dict(payload) == reconcile_item()

    def test_reads_a_violation_at_the_root_of_the_bucket(self) -> None:
        payload = payload_with(
            action="report_violation", values=[], location="s3://example-lake/"
        )

        item = ReconcileItem.from_dict(payload)

        assert item.location == S3Location("example-lake", "")
        assert item.to_dict() == payload

    @pytest.mark.parametrize(
        "field_name",
        ["database", "table", "values", "action", "location", "apply"],
    )
    def test_rejects_a_payload_missing_a_field(self, field_name: str) -> None:
        with pytest.raises(ReconcilePlanError):
            ReconcileItem.from_dict(payload_without(field_name))

    @pytest.mark.parametrize(("field_name", "malformed_value"), MALFORMED_FIELDS)
    def test_rejects_a_malformed_field(
        self, field_name: str, malformed_value: object
    ) -> None:
        with pytest.raises(ReconcilePlanError):
            ReconcileItem.from_dict(payload_with(**{field_name: malformed_value}))

    @pytest.mark.parametrize(("action", "values"), INCONSISTENT_ACTIONS_AND_VALUES)
    def test_rejects_an_action_that_does_not_fit_its_values(
        self, action: str, values: list[str]
    ) -> None:
        with pytest.raises(ReconcilePlanError):
            ReconcileItem.from_dict(payload_with(action=action, values=values))

    @pytest.mark.parametrize("values", UNUSABLE_PARTITION_VALUES)
    def test_rejects_values_that_cannot_name_a_partition(
        self, values: PartitionValues
    ) -> None:
        with pytest.raises(ReconcilePlanError):
            ReconcileItem.from_dict(payload_with(values=list(values)))

    def test_keeps_values_padded_with_whitespace_as_given(self) -> None:
        payload = payload_with(values=list(PADDED_PARTITION_VALUES))

        item = ReconcileItem.from_dict(payload)

        assert item.values == PADDED_PARTITION_VALUES
        assert item.to_dict() == payload

    @given(VALID_OR_ARBITRARY_PAYLOADS)
    def test_fails_with_nothing_but_a_plan_error_whatever_the_payload(
        self, payload: dict[str, object]
    ) -> None:
        with suppress(ReconcilePlanError):
            ReconcileItem.from_dict(payload)


class TestReconcileItemRoundTrip:
    @given(ITEMS)
    def test_survives_a_trip_through_a_dict(self, item: ReconcileItem) -> None:
        assert ReconcileItem.from_dict(item.to_dict()) == item

    @given(ITEMS)
    def test_survives_a_trip_through_json(self, item: ReconcileItem) -> None:
        wire_text = json.dumps(item.to_dict())

        assert ReconcileItem.from_dict(json.loads(wire_text)) == item


class TestReconcileItemValueSemantics:
    @pytest.mark.parametrize(
        "field_name", ["table", "values", "action", "location", "apply"]
    )
    def test_cannot_be_modified(self, field_name: str) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(reconcile_item(), field_name, None)

    def test_carries_no_instance_dictionary(self) -> None:
        assert not hasattr(reconcile_item(), "__dict__")
