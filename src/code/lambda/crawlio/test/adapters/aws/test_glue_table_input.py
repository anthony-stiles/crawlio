import json
import string
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from crawlio.adapters.aws.glue_table_input import GlueTableSnapshot
from crawlio.domain.catalog import CorruptSnapshot
from hypothesis import given, settings
from hypothesis import strategies as st

from ...contracts.catalog_contract import SNAPSHOTS_WITHOUT_A_TABLE_DEFINITION

JsonObject = dict[str, object]

STAMP = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
MEMBER_OF_A_LATER_GLUE_RELEASE = "MemberAddedByALaterGlueRelease"
STALE_FLAGS = (True, False)
VIEW_REPRESENTATIONS: list[JsonObject] = [
    {
        "Dialect": "SPARK",
        "DialectVersion": "3.5",
        "ViewOriginalText": "select id from inventory",
        "ViewExpandedText": "select id from example_db.inventory",
        "ValidationConnection": "example-connection",
    },
    {
        "Dialect": "ATHENA",
        "DialectVersion": "3",
        "ViewOriginalText": "select id from inventory limit 10",
        "ViewExpandedText": "select id from example_db.inventory limit 10",
    },
]
STORAGE_COLUMNS: list[JsonObject] = [{"Name": "id", "Type": "string"}]
STORAGE_SERDE: JsonObject = {
    "SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
    "Parameters": {"serialization.format": "1"},
}
PARTITION_KEYS: list[JsonObject] = [{"Name": "year", "Type": "string"}]
TARGET_TABLE: JsonObject = {"CatalogId": "123456789012", "DatabaseName": "example_db"}
VIEW_DEFINITION: JsonObject = {
    "IsProtected": True,
    "Representations": VIEW_REPRESENTATIONS,
}
NESTED_TABLE: JsonObject = {
    "Name": "inventory",
    "StorageDescriptor": {
        "Columns": STORAGE_COLUMNS,
        "Location": "s3://example-lake/inventory/",
        "SerdeInfo": STORAGE_SERDE,
    },
    "PartitionKeys": PARTITION_KEYS,
    "TargetTable": TARGET_TABLE,
    "ViewDefinition": VIEW_DEFINITION,
}


def with_later_member(members: JsonObject) -> JsonObject:
    return {**members, MEMBER_OF_A_LATER_GLUE_RELEASE: "ignored"}


def with_stale_flags(representations: list[JsonObject]) -> list[JsonObject]:
    return [
        {**representation, "IsStale": is_stale}
        for representation, is_stale in zip(representations, STALE_FLAGS, strict=True)
    ]


def parsed_from_text(table: JsonObject) -> GlueTableSnapshot:
    return GlueTableSnapshot.parse(json.dumps(table))


def table_with_storage(storage: JsonObject) -> JsonObject:
    return {
        "Name": "inventory",
        "StorageDescriptor": {"Columns": STORAGE_COLUMNS, **storage},
    }


SNAPSHOT_DERIVATIONS = [
    pytest.param(GlueTableSnapshot.from_table, id="from-table"),
    pytest.param(parsed_from_text, id="parse"),
]


NESTED_TABLE_WITH_MEMBERS_OF_A_LATER_GLUE_RELEASE: JsonObject = {
    **NESTED_TABLE,
    "StorageDescriptor": with_later_member(
        {
            "Columns": [with_later_member(column) for column in STORAGE_COLUMNS],
            "Location": "s3://example-lake/inventory/",
            "SerdeInfo": with_later_member(STORAGE_SERDE),
        }
    ),
    "PartitionKeys": [with_later_member(key) for key in PARTITION_KEYS],
    "TargetTable": with_later_member(TARGET_TABLE),
    "ViewDefinition": with_later_member(
        {
            **VIEW_DEFINITION,
            "Representations": [
                with_later_member(representation)
                for representation in VIEW_REPRESENTATIONS
            ],
        }
    ),
}
SERDE_WITH_FREE_FORM_KEYS: JsonObject = {
    **STORAGE_SERDE,
    "Parameters": {"IsStale": "false", "CreateTime": "kept"},
}
TABLE_WITH_FREE_FORM_KEYS_NAMED_LIKE_RESPONSE_MEMBERS: JsonObject = {
    "Name": "inventory",
    "Parameters": {"IsStale": "false", "Status": "kept"},
    "StorageDescriptor": {
        "Columns": STORAGE_COLUMNS,
        "Location": "s3://example-lake/inventory/",
        "Parameters": {"IsStale": "false", "VersionId": "kept"},
        "SerdeInfo": SERDE_WITH_FREE_FORM_KEYS,
    },
}
KEPT_MEMBERS: JsonObject = {
    "Name": "inventory",
    "Description": "stock levels",
    "Owner": "inventory-team",
    "Retention": 7,
    "StorageDescriptor": {
        "Columns": [
            {"Name": "id", "Type": "string", "Comment": "stock keeping unit"},
            {"Name": "price", "Type": "decimal(10,2)"},
        ],
        "Location": "s3://example-lake/inventory/",
        "SerdeInfo": {
            "SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe",
            "Parameters": {"serialization.format": "1"},
        },
    },
    "PartitionKeys": [{"Name": "year", "Type": "string"}],
    "ViewOriginalText": "select id from inventory",
    "ViewExpandedText": "select id from example_db.inventory",
    "TableType": "EXTERNAL_TABLE",
    "Parameters": {"classification": "json", "crawlio.owner": "example-prod"},
    "TargetTable": {"CatalogId": "123456789012", "DatabaseName": "example_db"},
    "ViewDefinition": {"IsProtected": True, "Definer": "example-view-role"},
}
GLUE_MANAGED_MEMBERS: JsonObject = {
    "DatabaseName": "example_db",
    "CreateTime": STAMP,
    "UpdateTime": STAMP,
    "LastAccessTime": STAMP,
    "LastAnalyzedTime": STAMP,
    "CreatedBy": "arn:aws:iam::123456789012:role/example-etl",
    "IsRegisteredWithLakeFormation": False,
    "CatalogId": "123456789012",
    "VersionId": "7",
    "FederatedTable": {"Identifier": "example-federation"},
    "IsMultiDialectView": False,
    "IsMaterializedView": False,
    "Status": {"State": "SUCCESS"},
    "MemberAddedByALaterGlueRelease": "ignored",
}
FULL_GLUE_TABLE: JsonObject = {**KEPT_MEMBERS, **GLUE_MANAGED_MEMBERS}
REVERSED_KEPT_MEMBERS: JsonObject = {
    name: KEPT_MEMBERS[name] for name in reversed(KEPT_MEMBERS)
}
COMPACT_TEXT_OF_SMALL_TABLE = (
    '{"Name":"inventory","Parameters":{"a":"1","b":"2"},"TableType":"EXTERNAL_TABLE"}'
)
SNAPSHOTS_WITH_A_MALFORMED_STORAGE_DESCRIPTOR = [
    pytest.param('{"Name":"inventory","StorageDescriptor":null}', id="null"),
    pytest.param('{"Name":"inventory","StorageDescriptor":[]}', id="list"),
    pytest.param('{"Name":"inventory","StorageDescriptor":"text"}', id="text"),
]
STORAGE_WITHOUT_A_USABLE_S3_LOCATION = [
    pytest.param({}, id="missing-location"),
    pytest.param({"Location": ""}, id="empty-location"),
    pytest.param({"Location": "hdfs://namenode/inventory/"}, id="non-s3-location"),
    pytest.param({"Location": "s3://"}, id="empty-bucket"),
    pytest.param({"Location": "s3://Not_A_Bucket/inventory/"}, id="invalid-bucket"),
    pytest.param({"Location": 5}, id="non-text-location"),
    pytest.param({"Location": None}, id="null-location"),
]
S3_LOCATIONS = [
    pytest.param("s3://example-lake", id="bucket-root-without-slash"),
    pytest.param("s3://example-lake/", id="bucket-root"),
    pytest.param("s3://example-lake/inventory/", id="prefix"),
    pytest.param("s3://example-lake/inventory/year=2026", id="prefix-without-slash"),
]
IDENTIFIERS = st.text(string.ascii_lowercase + "_", min_size=1, max_size=12)
FREE_TEXT = st.text(max_size=20)
TEXT_MAPS = st.dictionaries(FREE_TEXT, FREE_TEXT, max_size=4)
COLUMNS = st.lists(
    st.fixed_dictionaries(
        {"Name": IDENTIFIERS, "Type": st.sampled_from(["string", "bigint", "double"])},
        optional={"Comment": FREE_TEXT},
    ),
    max_size=5,
)
STORAGE_DESCRIPTORS = st.fixed_dictionaries(
    {"Columns": COLUMNS, "Location": st.just("s3://example-lake/inventory/")},
    optional={
        "Parameters": TEXT_MAPS,
        "Compressed": st.booleans(),
        "NumberOfBuckets": st.integers(min_value=0, max_value=16),
    },
)
TABLE_INPUTS = st.fixed_dictionaries(
    {"Name": IDENTIFIERS, "StorageDescriptor": STORAGE_DESCRIPTORS},
    optional={
        "Description": FREE_TEXT,
        "Owner": FREE_TEXT,
        "Retention": st.integers(min_value=0, max_value=365),
        "PartitionKeys": COLUMNS,
        "TableType": st.sampled_from(["EXTERNAL_TABLE", "VIRTUAL_VIEW"]),
        "Parameters": TEXT_MAPS,
    },
)


class TestGlueTableSnapshot:
    @pytest.mark.parametrize("member", KEPT_MEMBERS)
    def test_keeps_every_member_of_a_table_input(self, member: str) -> None:
        snapshot = GlueTableSnapshot.from_table(FULL_GLUE_TABLE)

        assert dict(snapshot.table_input())[member] == KEPT_MEMBERS[member]

    @pytest.mark.parametrize("member", GLUE_MANAGED_MEMBERS)
    def test_drops_every_member_that_glue_manages(self, member: str) -> None:
        snapshot = GlueTableSnapshot.from_table(FULL_GLUE_TABLE)

        assert member not in snapshot.table_input()

    @pytest.mark.parametrize("derive", SNAPSHOT_DERIVATIONS)
    def test_drops_the_stale_flag_of_every_view_representation(
        self, derive: Callable[[JsonObject], GlueTableSnapshot]
    ) -> None:
        table = {
            **NESTED_TABLE,
            "ViewDefinition": {
                **VIEW_DEFINITION,
                "Representations": with_stale_flags(VIEW_REPRESENTATIONS),
            },
        }

        snapshot = derive(table)

        assert dict(snapshot.table_input()) == NESTED_TABLE

    @pytest.mark.parametrize("derive", SNAPSHOT_DERIVATIONS)
    def test_drops_members_of_a_later_glue_release_at_every_depth(
        self, derive: Callable[[JsonObject], GlueTableSnapshot]
    ) -> None:
        snapshot = derive(NESTED_TABLE_WITH_MEMBERS_OF_A_LATER_GLUE_RELEASE)

        assert dict(snapshot.table_input()) == NESTED_TABLE

    @pytest.mark.parametrize("derive", SNAPSHOT_DERIVATIONS)
    def test_keeps_free_form_keys_that_are_named_like_response_members(
        self, derive: Callable[[JsonObject], GlueTableSnapshot]
    ) -> None:
        snapshot = derive(TABLE_WITH_FREE_FORM_KEYS_NAMED_LIKE_RESPONSE_MEMBERS)

        assert (
            dict(snapshot.table_input())
            == TABLE_WITH_FREE_FORM_KEYS_NAMED_LIKE_RESPONSE_MEMBERS
        )

    def test_text_is_compact_json_with_sorted_keys(self) -> None:
        table = {
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"b": "2", "a": "1"},
            "Name": "inventory",
        }

        snapshot = GlueTableSnapshot.from_table(table)

        assert snapshot.text == COMPACT_TEXT_OF_SMALL_TABLE

    def test_equal_definitions_have_identical_text_in_any_key_order(self) -> None:
        reordered = GlueTableSnapshot.from_table(REVERSED_KEPT_MEMBERS)

        original = GlueTableSnapshot.from_table(KEPT_MEMBERS)

        assert reordered.text == original.text

    def test_text_does_not_depend_on_members_that_glue_manages(self) -> None:
        with_managed_members = GlueTableSnapshot.from_table(FULL_GLUE_TABLE)

        without_managed_members = GlueTableSnapshot.from_table(KEPT_MEMBERS)

        assert with_managed_members.text == without_managed_members.text

    def test_parse_restores_the_table_input_of_the_text(self) -> None:
        original = GlueTableSnapshot.from_table(FULL_GLUE_TABLE)

        parsed = GlueTableSnapshot.parse(original.text)

        assert parsed.table_input() == original.table_input()

    def test_parsed_formatted_json_has_the_canonical_text_again(self) -> None:
        formatted = json.dumps(REVERSED_KEPT_MEMBERS, indent=2)

        parsed = GlueTableSnapshot.parse(formatted)

        assert parsed.text == GlueTableSnapshot.from_table(KEPT_MEMBERS).text

    def test_parse_drops_members_that_glue_manages(self) -> None:
        with_managed_members = json.dumps(FULL_GLUE_TABLE, default=str)

        parsed = GlueTableSnapshot.parse(with_managed_members)

        assert parsed.text == GlueTableSnapshot.from_table(KEPT_MEMBERS).text

    @pytest.mark.parametrize("text", SNAPSHOTS_WITHOUT_A_TABLE_DEFINITION)
    def test_parse_rejects_text_that_is_not_a_table_definition(self, text: str) -> None:
        with pytest.raises(CorruptSnapshot):
            GlueTableSnapshot.parse(text)

    @pytest.mark.parametrize("text", SNAPSHOTS_WITH_A_MALFORMED_STORAGE_DESCRIPTOR)
    def test_parse_rejects_a_storage_descriptor_that_is_not_an_object(
        self, text: str
    ) -> None:
        with pytest.raises(CorruptSnapshot):
            GlueTableSnapshot.parse(text)

    @pytest.mark.parametrize("derive", SNAPSHOT_DERIVATIONS)
    @pytest.mark.parametrize("storage", STORAGE_WITHOUT_A_USABLE_S3_LOCATION)
    def test_valid_table_input_rejects_storage_without_a_usable_s3_location(
        self,
        derive: Callable[[JsonObject], GlueTableSnapshot],
        storage: JsonObject,
    ) -> None:
        snapshot = derive(table_with_storage(storage))

        with pytest.raises(CorruptSnapshot):
            snapshot.valid_table_input("inventory")

    @pytest.mark.parametrize("location", S3_LOCATIONS)
    def test_valid_table_input_accepts_any_s3_location(self, location: str) -> None:
        snapshot = GlueTableSnapshot.from_table(
            table_with_storage({"Location": location})
        )

        table_input = snapshot.valid_table_input("renamed")

        assert table_input["Name"] == "renamed"
        assert table_input["StorageDescriptor"]["Location"] == location

    def test_table_input_is_a_fresh_copy_on_every_call(self) -> None:
        snapshot = GlueTableSnapshot.from_table(KEPT_MEMBERS)
        tampered = snapshot.table_input()
        tampered["Name"] = "tampered"
        tampered["StorageDescriptor"]["Location"] = "s3://elsewhere/"

        fresh = snapshot.table_input()

        assert fresh == GlueTableSnapshot.from_table(KEPT_MEMBERS).table_input()
        assert fresh["StorageDescriptor"]["Location"] == "s3://example-lake/inventory/"

    def test_snapshot_does_not_follow_later_changes_to_the_source_table(self) -> None:
        columns = [{"Name": "id", "Type": "string"}]
        table = {"Name": "inventory", "StorageDescriptor": {"Columns": columns}}
        snapshot = GlueTableSnapshot.from_table(table)
        text_before = snapshot.text

        columns.append({"Name": "price", "Type": "double"})

        assert snapshot.text == text_before
        assert len(snapshot.table_input()["StorageDescriptor"]["Columns"]) == 1

    @given(table=TABLE_INPUTS)
    @settings(max_examples=25, deadline=None)
    def test_text_survives_a_parse_round_trip(self, table: JsonObject) -> None:
        snapshot = GlueTableSnapshot.from_table(table)

        parsed = GlueTableSnapshot.parse(snapshot.text)

        assert parsed.text == snapshot.text
        assert dict(parsed.table_input()) == table

    @given(table=TABLE_INPUTS, data=st.data())
    @settings(max_examples=25, deadline=None)
    def test_text_does_not_depend_on_member_order(
        self, table: JsonObject, data: st.DataObject
    ) -> None:
        shuffled = dict(data.draw(st.permutations(list(table.items()))))

        assert (
            GlueTableSnapshot.from_table(shuffled).text
            == GlueTableSnapshot.from_table(table).text
        )
