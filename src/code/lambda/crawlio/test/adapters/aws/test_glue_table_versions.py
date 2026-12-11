import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import accumulate, batched, pairwise

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from crawlio.adapters.aws.glue_table_versions import (
    GlueTableVersions,
    GlueTableVersionsError,
)
from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef
from crawlio.ports.table_versions import TableVersions
from moto import mock_aws
from mypy_boto3_glue import GlueClient
from mypy_boto3_glue.type_defs import TableInputTypeDef

from ...contracts.table_versions_contract import (
    DATABASE,
    INVENTORY,
    TableVersionsContract,
    listed_versions,
)

JsonObject = dict[str, object]
VersionsOperation = Callable[[GlueTableVersions], None]

CATALOG_ID = "123456789012"
CREATED_AT = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
UPDATED_AT = CREATED_AT + timedelta(days=26)
LATER_UPDATED_AT = UPDATED_AT + timedelta(hours=5)
VERSIONS_PER_DELETE_CALL = 100
VERSIONS_FOR_THREE_DELETE_CALLS = 250
VERSIONS_FOR_TWO_DELETE_CALLS = 101
FIRST_VERSION_NUMBER = 1000
MOTO_DELETE_REASON = (
    "moto 5.2 does not implement BatchDeleteTableVersion; "
    "covered by TestGlueTableVersionsDeletion"
)
DELETION_FAILURE_FRAGMENTS = (
    "1003",
    "InternalServiceException",
    "try again later",
    "1120",
    "ResourceNumberLimitExceededException",
    "too many versions",
)
GLUE_MANAGED_MEMBERS = (
    "DatabaseName",
    "CreateTime",
    "UpdateTime",
    "CatalogId",
    "VersionId",
)
RICH_TABLE_INPUT: TableInputTypeDef = {
    "Name": INVENTORY.name,
    "Description": "stock levels",
    "Owner": "inventory-team",
    "Retention": 7,
    "TableType": "EXTERNAL_TABLE",
    "Parameters": {"classification": "parquet", "notes": "kept"},
    "PartitionKeys": [{"Name": "year", "Type": "string", "Comment": "partition year"}],
    "StorageDescriptor": {
        "Columns": [{"Name": "id", "Type": "string", "Comment": "identifier"}],
        "Location": "s3://example-lake/inventory/",
        "BucketColumns": ["id"],
        "SerdeInfo": {"Parameters": {"unknown.parameter": "kept"}},
    },
}
STORED_MEMBERS: JsonObject = dict(RICH_TABLE_INPUT)
INVENTORY_PARAMETERS: JsonObject = {
    "DatabaseName": DATABASE,
    "TableName": INVENTORY.name,
}
NO_ERRORS: JsonObject = {"Errors": []}
DELETION_CALL_SIZES = [
    pytest.param((100,), id="exactly-one-hundred"),
    pytest.param((100, 1), id="one-hundred-and-one"),
]


def chunks_of[Item](items: Sequence[Item], size: int) -> list[tuple[Item, ...]]:
    return list(batched(items, size, strict=False))


def calls_of_sizes[Item](
    items: Sequence[Item], sizes: Sequence[int]
) -> list[Sequence[Item]]:
    stops = accumulate(sizes, initial=0)

    return [items[start:stop] for start, stop in pairwise(stops)]


def version_ids(count: int, first: int = FIRST_VERSION_NUMBER) -> list[str]:
    return [str(number) for number in range(first, first + count)]


def canonical_text(members: Mapping[str, object]) -> str:
    return json.dumps(members, sort_keys=True, separators=(",", ":"))


def stored_table(
    version_id: str, created_at: datetime, updated_at: datetime | None
) -> JsonObject:
    table: JsonObject = {
        **STORED_MEMBERS,
        "DatabaseName": DATABASE,
        "CatalogId": CATALOG_ID,
        "VersionId": version_id,
        "CreateTime": created_at,
        "IsRegisteredWithLakeFormation": False,
    }
    if updated_at is not None:
        table["UpdateTime"] = updated_at

    return table


def stored_version(
    version_id: str,
    created_at: datetime = CREATED_AT,
    updated_at: datetime | None = UPDATED_AT,
) -> JsonObject:
    return {
        "VersionId": version_id,
        "Table": stored_table(version_id, created_at, updated_at),
    }


def listing_parameters(**members: object) -> JsonObject:
    return {**INVENTORY_PARAMETERS, **members}


def deletion_parameters(ids: Sequence[str]) -> JsonObject:
    return {**INVENTORY_PARAMETERS, "VersionIds": list(ids)}


def with_catalog_id(parameters: JsonObject, catalog_id: str | None) -> JsonObject:
    if catalog_id is None:
        return parameters

    return {**parameters, "CatalogId": catalog_id}


def entry_error(version_id: str, code: str, message: str) -> JsonObject:
    return {
        "TableName": INVENTORY.name,
        "VersionId": version_id,
        "ErrorDetail": {"ErrorCode": code, "ErrorMessage": message},
    }


def has_pending_responses(stubber: Stubber) -> bool:
    try:
        stubber.assert_no_pending_responses()
    except AssertionError:
        return True

    return False


@pytest.fixture
def moto_client(aws_session: boto3.Session) -> Iterator[GlueClient]:
    with mock_aws():
        client = aws_session.client("glue")
        client.create_database(DatabaseInput={"Name": DATABASE})
        yield client


@pytest.fixture
def stub_client(aws_session: boto3.Session) -> GlueClient:
    return aws_session.client("glue")


@pytest.fixture
def stubber(stub_client: GlueClient) -> Iterator[Stubber]:
    with Stubber(stub_client) as active:
        yield active
        active.assert_no_pending_responses()


@pytest.fixture
def stubbed_versions(stub_client: GlueClient, stubber: Stubber) -> GlueTableVersions:
    return GlueTableVersions(stub_client)


@dataclass(frozen=True, slots=True)
class StubbedCall:
    method: str
    parameters: JsonObject
    response: JsonObject
    invoke: VersionsOperation


def list_every_version(table_versions: GlueTableVersions) -> None:
    list(table_versions.list_versions(INVENTORY))


def delete_two_versions(table_versions: GlueTableVersions) -> None:
    table_versions.delete_versions(INVENTORY, version_ids(2))


STUBBED_CALLS = [
    pytest.param(
        StubbedCall(
            "get_table_versions",
            listing_parameters(),
            {"TableVersions": [stored_version("1000")]},
            list_every_version,
        ),
        id="list-versions",
    ),
    pytest.param(
        StubbedCall(
            "batch_delete_table_version",
            deletion_parameters(version_ids(2)),
            NO_ERRORS,
            delete_two_versions,
        ),
        id="delete-versions",
    ),
]
CATALOG_IDS = [
    pytest.param(None, id="default-catalog"),
    pytest.param(CATALOG_ID, id="explicit-catalog"),
]


class TestGlueTableVersions(TableVersionsContract):
    moto_client: GlueClient

    @pytest.fixture
    def table_versions(self, moto_client: GlueClient) -> TableVersions:
        self.moto_client = moto_client

        return GlueTableVersions(moto_client)

    def add_version(self, table_versions: TableVersions, ref: TableRef) -> str:
        definition: TableInputTypeDef = {
            **RICH_TABLE_INPUT,
            "Name": ref.name,
        }
        try:
            self.moto_client.update_table(
                DatabaseName=ref.database, TableInput=definition
            )
        except self.moto_client.exceptions.EntityNotFoundException:
            self.moto_client.create_table(
                DatabaseName=ref.database, TableInput=definition
            )

        stored = self.moto_client.get_table(DatabaseName=ref.database, Name=ref.name)

        return stored["Table"]["VersionId"]

    @pytest.mark.skip(reason=MOTO_DELETE_REASON)
    def test_delete_removes_exactly_the_given_versions(
        self, table_versions: TableVersions
    ) -> None: ...

    @pytest.mark.skip(reason=MOTO_DELETE_REASON)
    def test_deleting_unknown_versions_is_not_an_error(
        self, table_versions: TableVersions
    ) -> None: ...

    @pytest.mark.skip(reason=MOTO_DELETE_REASON)
    def test_deleting_the_same_versions_twice_is_not_an_error(
        self, table_versions: TableVersions
    ) -> None: ...

    @pytest.mark.skip(reason=MOTO_DELETE_REASON)
    def test_deleting_versions_of_one_table_leaves_another_untouched(
        self, table_versions: TableVersions
    ) -> None: ...

    @pytest.mark.skip(reason=MOTO_DELETE_REASON)
    def test_deleting_by_the_version_ids_of_another_table_leaves_the_table_untouched(
        self, table_versions: TableVersions
    ) -> None: ...

    @pytest.mark.skip(reason=MOTO_DELETE_REASON)
    def test_deleted_version_ids_are_not_reused(
        self, table_versions: TableVersions
    ) -> None: ...


class TestGlueTableVersionsOnMoto:
    def test_listed_snapshot_is_the_canonical_table_input_without_glue_managed_members(
        self, moto_client: GlueClient
    ) -> None:
        moto_client.create_table(DatabaseName=DATABASE, TableInput=RICH_TABLE_INPUT)

        (version,) = listed_versions(GlueTableVersions(moto_client))

        assert version.snapshot == canonical_text(RICH_TABLE_INPUT)
        assert not any(
            member in json.loads(version.snapshot) for member in GLUE_MANAGED_MEMBERS
        )

    def test_listed_version_id_is_the_version_id_glue_reports_for_the_table(
        self, moto_client: GlueClient
    ) -> None:
        moto_client.create_table(DatabaseName=DATABASE, TableInput=RICH_TABLE_INPUT)
        moto_client.update_table(DatabaseName=DATABASE, TableInput=RICH_TABLE_INPUT)
        current = moto_client.get_table(DatabaseName=DATABASE, Name=INVENTORY.name)

        listed = listed_versions(GlueTableVersions(moto_client))

        assert current["Table"]["VersionId"] in {item.version_id for item in listed}

    def test_version_of_a_table_never_updated_is_stamped_with_its_creation_time(
        self, moto_client: GlueClient
    ) -> None:
        moto_client.create_table(DatabaseName=DATABASE, TableInput=RICH_TABLE_INPUT)
        created = moto_client.get_table(DatabaseName=DATABASE, Name=INVENTORY.name)

        (version,) = listed_versions(GlueTableVersions(moto_client))

        assert version.updated_at == created["Table"]["CreateTime"]


class TestGlueTableVersionsListing:
    def test_lists_each_version_with_its_id_update_time_and_canonical_snapshot(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_response(
            "get_table_versions",
            {
                "TableVersions": [
                    stored_version("1000", updated_at=UPDATED_AT),
                    stored_version("1001", updated_at=LATER_UPDATED_AT),
                ]
            },
            listing_parameters(),
        )

        listed = listed_versions(stubbed_versions)

        assert listed == [
            TableVersion("1000", UPDATED_AT, canonical_text(STORED_MEMBERS)),
            TableVersion("1001", LATER_UPDATED_AT, canonical_text(STORED_MEMBERS)),
        ]

    def test_version_without_an_update_time_is_stamped_with_its_creation_time(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1000", updated_at=None)]},
            listing_parameters(),
        )

        (version,) = listed_versions(stubbed_versions)

        assert version.updated_at == CREATED_AT

    def test_follows_next_tokens_until_the_last_page(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1000")], "NextToken": "second-page"},
            listing_parameters(),
        )
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1001")], "NextToken": "third-page"},
            listing_parameters(NextToken="second-page"),
        )
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1002")]},
            listing_parameters(NextToken="third-page"),
        )

        listed = listed_versions(stubbed_versions)

        assert [version.version_id for version in listed] == ["1000", "1001", "1002"]

    def test_requests_pages_only_as_the_listing_advances(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1000")], "NextToken": "second-page"},
            listing_parameters(),
        )
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1001")]},
            listing_parameters(NextToken="second-page"),
        )

        listing = stubbed_versions.list_versions(INVENTORY)
        pending_before_iterating = has_pending_responses(stubber)
        first = next(listing)
        pending_after_first_version = has_pending_responses(stubber)
        rest = list(listing)

        assert pending_before_iterating
        assert pending_after_first_version
        assert [first.version_id, *(version.version_id for version in rest)] == [
            "1000",
            "1001",
        ]
        stubber.assert_no_pending_responses()

    def test_missing_table_lists_nothing(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_client_error(
            "get_table_versions",
            "EntityNotFoundException",
            expected_params=listing_parameters(),
        )

        assert listed_versions(stubbed_versions) == []


class TestGlueTableVersionsDeletion:
    def test_deletes_at_most_one_hundred_versions_per_call(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        ids = version_ids(VERSIONS_FOR_THREE_DELETE_CALLS)
        for batch in chunks_of(ids, VERSIONS_PER_DELETE_CALL):
            stubber.add_response(
                "batch_delete_table_version", NO_ERRORS, deletion_parameters(batch)
            )

        stubbed_versions.delete_versions(INVENTORY, ids)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("call_sizes", DELETION_CALL_SIZES)
    def test_splits_deletions_exactly_at_one_hundred_versions(
        self,
        stubber: Stubber,
        stubbed_versions: GlueTableVersions,
        call_sizes: tuple[int, ...],
    ) -> None:
        ids = version_ids(sum(call_sizes))
        for batch in calls_of_sizes(ids, call_sizes):
            stubber.add_response(
                "batch_delete_table_version", NO_ERRORS, deletion_parameters(batch)
            )

        stubbed_versions.delete_versions(INVENTORY, ids)

        stubber.assert_no_pending_responses()

    def test_deletes_each_requested_version_once_in_request_order(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_response(
            "batch_delete_table_version",
            NO_ERRORS,
            deletion_parameters(["1002", "1001", "1003"]),
        )

        stubbed_versions.delete_versions(
            INVENTORY, ["1002", "1001", "1002", "1003", "1001"]
        )

        stubber.assert_no_pending_responses()

    def test_deleting_nothing_makes_no_call(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubbed_versions.delete_versions(INVENTORY, [])

        stubber.assert_no_pending_responses()

    def test_versions_that_no_longer_exist_are_not_an_error(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_response(
            "batch_delete_table_version",
            {
                "Errors": [
                    entry_error("1001", "EntityNotFoundException", "Version not found")
                ]
            },
            deletion_parameters(["1000", "1001"]),
        )

        stubbed_versions.delete_versions(INVENTORY, ["1000", "1001"])

        stubber.assert_no_pending_responses()

    def test_missing_table_has_no_versions_left_to_delete(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        stubber.add_client_error(
            "batch_delete_table_version",
            "EntityNotFoundException",
            expected_params=deletion_parameters(["1000", "1001"]),
        )

        stubbed_versions.delete_versions(INVENTORY, ["1000", "1001"])

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(
        "version_count",
        [VERSIONS_FOR_TWO_DELETE_CALLS, VERSIONS_FOR_THREE_DELETE_CALLS],
    )
    def test_makes_no_further_call_when_the_table_is_gone_at_the_first_chunk(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions, version_count: int
    ) -> None:
        ids = version_ids(version_count)
        first_chunk = chunks_of(ids, VERSIONS_PER_DELETE_CALL)[0]
        stubber.add_client_error(
            "batch_delete_table_version",
            "EntityNotFoundException",
            expected_params=deletion_parameters(first_chunk),
        )

        stubbed_versions.delete_versions(INVENTORY, ids)

        stubber.assert_no_pending_responses()

    def test_makes_no_further_call_when_the_table_is_gone_at_a_later_chunk(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        ids = version_ids(VERSIONS_FOR_THREE_DELETE_CALLS)
        first_chunk, second_chunk, _ = chunks_of(ids, VERSIONS_PER_DELETE_CALL)
        stubber.add_response(
            "batch_delete_table_version", NO_ERRORS, deletion_parameters(first_chunk)
        )
        stubber.add_client_error(
            "batch_delete_table_version",
            "EntityNotFoundException",
            expected_params=deletion_parameters(second_chunk),
        )

        stubbed_versions.delete_versions(INVENTORY, ids)

        stubber.assert_no_pending_responses()

    def test_drops_earlier_failures_when_the_table_is_gone_at_a_later_chunk(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        ids = version_ids(VERSIONS_FOR_THREE_DELETE_CALLS)
        first_chunk, second_chunk, _ = chunks_of(ids, VERSIONS_PER_DELETE_CALL)
        stubber.add_response(
            "batch_delete_table_version",
            {
                "Errors": [
                    entry_error(
                        first_chunk[3], "InternalServiceException", "try again later"
                    )
                ]
            },
            deletion_parameters(first_chunk),
        )
        stubber.add_client_error(
            "batch_delete_table_version",
            "EntityNotFoundException",
            expected_params=deletion_parameters(second_chunk),
        )

        stubbed_versions.delete_versions(INVENTORY, ids)

        stubber.assert_no_pending_responses()

    def test_reports_failed_entries_after_deleting_the_remaining_chunks(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions
    ) -> None:
        ids = version_ids(150)
        first_chunk, second_chunk = chunks_of(ids, VERSIONS_PER_DELETE_CALL)
        stubber.add_response(
            "batch_delete_table_version",
            {
                "Errors": [
                    entry_error(
                        first_chunk[3], "InternalServiceException", "try again later"
                    ),
                    entry_error(
                        first_chunk[4], "EntityNotFoundException", "Version not found"
                    ),
                ]
            },
            deletion_parameters(first_chunk),
        )
        stubber.add_response(
            "batch_delete_table_version",
            {
                "Errors": [
                    entry_error(
                        second_chunk[20],
                        "ResourceNumberLimitExceededException",
                        "too many versions",
                    )
                ]
            },
            deletion_parameters(second_chunk),
        )

        with pytest.raises(GlueTableVersionsError) as raised:
            stubbed_versions.delete_versions(INVENTORY, ids)

        message = str(raised.value)
        assert all(fragment in message for fragment in DELETION_FAILURE_FRAGMENTS)
        assert "1004" not in message
        assert "EntityNotFoundException" not in message


class TestGlueTableVersionsRequestScope:
    @pytest.mark.parametrize("call", STUBBED_CALLS)
    @pytest.mark.parametrize("catalog_id", CATALOG_IDS)
    def test_sends_the_catalog_id_only_when_one_is_configured(
        self,
        stubber: Stubber,
        stub_client: GlueClient,
        call: StubbedCall,
        catalog_id: str | None,
    ) -> None:
        stubber.add_response(
            call.method, call.response, with_catalog_id(call.parameters, catalog_id)
        )

        call.invoke(GlueTableVersions(stub_client, catalog_id))

        stubber.assert_no_pending_responses()

    def test_sends_the_catalog_id_with_every_page_request(
        self, stubber: Stubber, stub_client: GlueClient
    ) -> None:
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1000")], "NextToken": "second-page"},
            listing_parameters(CatalogId=CATALOG_ID),
        )
        stubber.add_response(
            "get_table_versions",
            {"TableVersions": [stored_version("1001")]},
            listing_parameters(CatalogId=CATALOG_ID, NextToken="second-page"),
        )

        listed = listed_versions(GlueTableVersions(stub_client, CATALOG_ID))

        assert len(listed) == 2

    def test_sends_the_catalog_id_with_every_delete_chunk(
        self, stubber: Stubber, stub_client: GlueClient
    ) -> None:
        ids = version_ids(VERSIONS_PER_DELETE_CALL + 1)
        for batch in chunks_of(ids, VERSIONS_PER_DELETE_CALL):
            stubber.add_response(
                "batch_delete_table_version",
                NO_ERRORS,
                deletion_parameters(batch) | {"CatalogId": CATALOG_ID},
            )

        GlueTableVersions(stub_client, CATALOG_ID).delete_versions(INVENTORY, ids)

        stubber.assert_no_pending_responses()


class TestGlueTableVersionsUnexpectedFailures:
    @pytest.mark.parametrize("call", STUBBED_CALLS)
    def test_aws_failures_outside_the_port_contract_propagate_unchanged(
        self, stubber: Stubber, stubbed_versions: GlueTableVersions, call: StubbedCall
    ) -> None:
        stubber.add_client_error(
            call.method, "AccessDeniedException", expected_params=call.parameters
        )

        with pytest.raises(ClientError) as raised:
            call.invoke(stubbed_versions)

        assert raised.value.response["Error"]["Code"] == "AccessDeniedException"
