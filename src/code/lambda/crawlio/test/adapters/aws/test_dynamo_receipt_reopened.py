import re
from collections.abc import Callable, Iterator, Mapping, Sequence

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.model import OperationModel
from botocore.stub import Stubber
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.state import Receipt, ReceiptStatus, StateError
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table
from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef

from ...contracts.receipt_store_contract import (
    INVENTORY,
    KEY,
    LEASE,
    OTHER_KEY,
    OTHER_KEY_VERSION,
    OTHER_KEY_VERSIONED_VERSION,
    RATES,
    REWRITTEN_VERSION,
    SEQUENCED_VERSION,
    STAGED_ENVELOPES,
    START,
    VERSION,
    VERSIONED_VERSION,
    acquired_claim,
    complete_for_table,
    in_listing_order,
    quarantine,
    quarantine_and_reopen,
    take_over,
)
from .test_dynamo_receipt_store import (
    COMPLETED_AT_TEXT,
    COMPLETION_DELAY,
    COMPLETION_DELAY_TEXT,
    CONDITION_FAILED,
    FINAL_STATUSES,
    FULLY_DESCRIBED_VERSION,
    OTHER_HOLDER_TOKEN,
    RECEIPT_INDEX,
    THROTTLING,
    UNREOPENABLE_OBJECTS,
    PrepareObject,
    RawItem,
    RecordedRequest,
    StoredItem,
    create_objects_table,
    index_attributes,
    index_sort_key,
    item_key,
    location_of,
    milliseconds_since_epoch,
    operations_of,
    quarantine_with_every_detail,
    query_page,
    stored_items,
    stored_metadata,
    wire,
)

GET_ITEM = "GetItem"
UPDATE_ITEM = "UpdateItem"
QUERY = "Query"
CLAIMED_OBJECT = "claimedObject"
EXPIRY = "expiresAt"
TABLE_AND_INDEX = ("table", "gsi1pk", "gsi1sk")
LEFT_BY_A_FULL_COMPLETION = (
    EXPIRY,
    "updatedAt",
    "partition",
    "partitionKeys",
    "partitionTable",
    "fingerprint",
    "recordCount",
    "recordCountQuality",
)
REMOVED_BY_A_REOPEN = (
    "token",
    "leaseUntil",
    "pendingEnvelopes",
    *LEFT_BY_A_FULL_COMPLETION,
)
NAME_PLACEHOLDER = re.compile(r"#\w+")
VALUE_PLACEHOLDER = re.compile(r":\w+")
PINNED_QUERY_PARAMETERS = (
    "IndexName",
    "KeyConditionExpression",
    "ExpressionAttributeNames",
    "ExpressionAttributeValues",
    "ExclusiveStartKey",
)
REOPENED_QUERY: dict[str, object] = {
    "IndexName": RECEIPT_INDEX,
    "KeyConditionExpression": "#n0 = :v0",
    "ExpressionAttributeNames": {"#n0": "gsi1pk"},
    "ExpressionAttributeValues": {":v0": "TABLE#example_db.inventory#reopened"},
}
REOPENED_TABLE_AND_INDEX: dict[str, object] = {
    "table": INVENTORY.qualified_name,
    "gsi1pk": "TABLE#example_db.inventory#reopened",
    "gsi1sk": index_sort_key(COMPLETED_AT_TEXT, KEY),
}
CLAIMED_VERSION: dict[str, TableAttributeValueTypeDef] = {
    "bucket": KEY.bucket,
    "key": KEY.key,
    "size": 1024,
    "etag": "etag-1",
}
RequestedChange = Callable[[StoredItem], StoredItem]
AfterReopen = Callable[[DynamoReceiptStore, ManualClock], None]


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(START)


@pytest.fixture
def table(aws_session: boto3.Session) -> Iterator[Table]:
    with mock_aws():
        yield create_objects_table(aws_session.resource("dynamodb"))


@pytest.fixture
def store(table: Table, clock: ManualClock) -> DynamoReceiptStore:
    return DynamoReceiptStore(table, clock)


@pytest.fixture
def recorded_requests(table: Table) -> list[RecordedRequest]:
    requests: list[RecordedRequest] = []

    def record(
        params: Mapping[str, object], model: OperationModel, **_: object
    ) -> None:
        requests.append(RecordedRequest(model.name, dict(params)))

    table.meta.client.meta.events.register("provide-client-params.dynamodb", record)

    return requests


def reopened_partition(table: TableRef) -> str:
    return f"TABLE#{table.qualified_name}#reopened"


def stored_item(table: Table, version: ObjectVersion = VERSION) -> StoredItem:
    return table.get_item(Key=item_key(version), ConsistentRead=True)["Item"]


def kept_table_and_index(item: RawItem) -> dict[str, object]:
    return {name: item[name] for name in TABLE_AND_INDEX if name in item}


def without_attributes(item: StoredItem, names: Sequence[str]) -> StoredItem:
    return {name: value for name, value in item.items() if name not in names}


def run_before_the_update(table: Table, action: Callable[[], object]) -> None:
    ran = False

    def run(**_: object) -> None:
        nonlocal ran
        if not ran:
            ran = True
            action()

    table.meta.client.meta.events.register(
        "provide-client-params.dynamodb.UpdateItem", run
    )


def replace_before_the_update(table: Table, racing: StoredItem) -> None:
    run_before_the_update(table, lambda: table.put_item(Item=racing))


def delete_before_the_update(table: Table, version: ObjectVersion) -> None:
    run_before_the_update(table, lambda: table.delete_item(Key=item_key(version)))


def requarantined_under_another_table(item: StoredItem) -> StoredItem:
    return {
        **item,
        "table": RATES.qualified_name,
        "gsi1pk": f"TABLE#{RATES.qualified_name}#quarantined",
    }


def requarantined_without_a_table(item: StoredItem) -> StoredItem:
    return without_attributes(item, TABLE_AND_INDEX)


def reopened_by_another_actor(item: StoredItem) -> StoredItem:
    return {**item, "status": "processing"}


def reopened_and_claimed_by_another_actor(item: StoredItem) -> StoredItem:
    return {
        **item,
        "status": "processing",
        "token": OTHER_HOLDER_TOKEN,
        "leaseUntil": milliseconds_since_epoch(START + LEASE),
    }


def requarantined_under_a_table(item: StoredItem) -> StoredItem:
    return {
        **item,
        "table": INVENTORY.qualified_name,
        "gsi1pk": f"TABLE#{INVENTORY.qualified_name}#quarantined",
        "gsi1sk": index_sort_key(COMPLETION_DELAY_TEXT, KEY),
    }


def requarantined_later_under_the_same_table(item: StoredItem) -> StoredItem:
    return {
        **item,
        "updatedAt": COMPLETION_DELAY_TEXT,
        "gsi1sk": index_sort_key(COMPLETION_DELAY_TEXT, KEY),
    }


def claimed_object_as_text(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: "claimed"}


def claimed_object_as_number(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: 7}


def claimed_object_as_list(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: [CLAIMED_VERSION]}


def claimed_object_as_empty_map(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: {}}


def missing_claimed_object(item: StoredItem) -> StoredItem:
    return without_attributes(item, [CLAIMED_OBJECT])


def claimed_object_without_an_etag(item: StoredItem) -> StoredItem:
    return {
        **item,
        CLAIMED_OBJECT: {
            name: value for name, value in CLAIMED_VERSION.items() if name != "etag"
        },
    }


def claimed_object_with_a_size_as_text(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: {**CLAIMED_VERSION, "size": "1024"}}


def claimed_object_of_another_generation(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: {**CLAIMED_VERSION, "etag": "etag-2"}}


def claimed_object_of_another_object(item: StoredItem) -> StoredItem:
    return {**item, CLAIMED_OBJECT: {**CLAIMED_VERSION, "key": OTHER_KEY.key}}


def claim(store: DynamoReceiptStore, _clock: ManualClock) -> None:
    acquired_claim(store)


def claim_and_stage(store: DynamoReceiptStore, _clock: ManualClock) -> None:
    store.stage(acquired_claim(store), STAGED_ENVELOPES)


def claim_and_release(store: DynamoReceiptStore, _clock: ManualClock) -> None:
    store.release(acquired_claim(store))


def take_over_an_expired_lease(store: DynamoReceiptStore, clock: ManualClock) -> None:
    take_over(store, clock)


def quarantine_without_a_table_and_reopen(store: DynamoReceiptStore) -> None:
    complete_for_table(store, VERSION, ReceiptStatus.QUARANTINED, None)
    store.reopen(VERSION)


def reopened_items(
    table: Table, store: DynamoReceiptStore, versions: Sequence[ObjectVersion]
) -> list[StoredItem]:
    for version in versions:
        quarantine_and_reopen(store, version)

    return [stored_item(table, version) for version in versions]


def stub_pages(stubber: Stubber, pages: Sequence[Sequence[StoredItem]]) -> None:
    for number, page in enumerate(pages, start=1):
        continuation = page[-1] if number < len(pages) else None
        stubber.add_response("query", query_page(page, continuation))


def pinned_query_parameters(request: RecordedRequest) -> dict[str, object]:
    return {
        name: value
        for name, value in request.parameters.items()
        if name in PINNED_QUERY_PARAMETERS
    }


def last_key_of(item: StoredItem) -> dict[str, TableAttributeValueTypeDef]:
    return {"pk": item["pk"], "sk": item["sk"]}


TABLEFUL_RACES = [
    pytest.param(
        requarantined_under_another_table, id="requarantined-under-another-table"
    ),
    pytest.param(requarantined_without_a_table, id="requarantined-without-a-table"),
    pytest.param(reopened_by_another_actor, id="reopened-by-another-actor"),
    pytest.param(
        reopened_and_claimed_by_another_actor,
        id="reopened-and-claimed-by-another-actor",
    ),
]
CORRUPT_CLAIMED_OBJECTS = [
    pytest.param(claimed_object_as_text, id="text"),
    pytest.param(claimed_object_as_number, id="number"),
    pytest.param(claimed_object_as_list, id="list"),
    pytest.param(claimed_object_as_empty_map, id="empty-map"),
    pytest.param(missing_claimed_object, id="missing"),
    pytest.param(claimed_object_without_an_etag, id="without-an-etag"),
    pytest.param(claimed_object_with_a_size_as_text, id="with-a-size-as-text"),
    pytest.param(claimed_object_of_another_generation, id="of-another-generation"),
    pytest.param(claimed_object_of_another_object, id="of-another-object"),
]
CORRUPT_TABLES = [
    pytest.param(7, id="number"),
    pytest.param(["example_db.inventory"], id="list"),
    pytest.param("inventory", id="without-a-database"),
    pytest.param("", id="empty"),
]
LAKE = "lake"
LAKE_WITH_A_SUFFIX = "lake-2"
VERSIONS_UNDER_SHARED_PREFIXES = [
    ObjectVersion(ObjectKey(LAKE, "part/0.parquet"), 1024, "etag-1"),
    ObjectVersion(ObjectKey(LAKE, "part.parquet"), 1024, "etag-1"),
    ObjectVersion(ObjectKey(LAKE_WITH_A_SUFFIX, "part.parquet"), 1024, "etag-1"),
    ObjectVersion(ObjectKey(LAKE, "part-0.parquet"), 1024, "etag-1"),
]
ORDERED_BY_URI_TEXT = [
    VERSIONS_UNDER_SHARED_PREFIXES[2],
    VERSIONS_UNDER_SHARED_PREFIXES[3],
    VERSIONS_UNDER_SHARED_PREFIXES[1],
    VERSIONS_UNDER_SHARED_PREFIXES[0],
]
OPERATIONS_AFTER_A_REOPEN = [
    pytest.param(claim, id="claim"),
    pytest.param(claim_and_stage, id="claim-and-stage"),
    pytest.param(claim_and_release, id="claim-and-release"),
    pytest.param(take_over_an_expired_lease, id="take-over-of-an-expired-lease"),
]
REOPENED_VERSIONS = [
    pytest.param(VERSION, id="etag-version"),
    pytest.param(FULLY_DESCRIBED_VERSION, id="sequencer-version-id-and-checksum"),
]
REOPENED_IN = [
    pytest.param(INVENTORY, id="inventory"),
    pytest.param(RATES, id="rates"),
]
PAGES_OF_REOPENED_VERSIONS = [
    [OTHER_KEY_VERSION, REWRITTEN_VERSION],
    [VERSIONED_VERSION, OTHER_KEY_VERSIONED_VERSION],
    [VERSION],
]


class TestDynamoReceiptStoreReopenRequests:
    @pytest.mark.parametrize(
        "quarantined_in",
        [INVENTORY, None],
        ids=["with-a-table", "without-a-table"],
    )
    def test_reopening_is_a_consistent_read_then_one_conditional_update(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        quarantined_in: TableRef | None,
    ) -> None:
        complete_for_table(store, VERSION, ReceiptStatus.QUARANTINED, quarantined_in)
        recorded_requests.clear()

        reopened = store.reopen(VERSION)

        assert reopened is True
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM]
        read, update = recorded_requests
        assert read.parameters["Key"] == item_key(VERSION)
        assert read.parameters["ConsistentRead"] is True
        assert update.parameters["Key"] == item_key(VERSION)

    @pytest.mark.parametrize(
        "quarantined_in",
        [INVENTORY, None],
        ids=["with-a-table", "without-a-table"],
    )
    def test_the_update_of_a_reopen_is_in_string_form_declaring_exactly_what_it_uses(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        quarantined_in: TableRef | None,
    ) -> None:
        complete_for_table(store, VERSION, ReceiptStatus.QUARANTINED, quarantined_in)
        recorded_requests.clear()

        store.reopen(VERSION)

        parameters = recorded_requests[-1].parameters
        update = parameters["UpdateExpression"]
        condition = parameters["ConditionExpression"]
        assert isinstance(update, str)
        assert isinstance(condition, str)
        names = parameters["ExpressionAttributeNames"]
        values = parameters.get("ExpressionAttributeValues", {})
        assert isinstance(names, dict)
        assert isinstance(values, dict)
        expressions = f"{update} {condition}"
        assert set(names) == set(NAME_PLACEHOLDER.findall(expressions))
        assert set(values) == set(VALUE_PLACEHOLDER.findall(expressions))

    @pytest.mark.parametrize("prepare", UNREOPENABLE_OBJECTS)
    def test_reopening_an_object_that_is_not_quarantined_reads_it_and_writes_nothing(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        prepare: PrepareObject,
    ) -> None:
        prepare(store)
        recorded_requests.clear()

        reopened = store.reopen(VERSION)

        assert reopened is False
        assert operations_of(recorded_requests) == [GET_ITEM]

    def test_reopening_an_unknown_object_reads_it_and_writes_nothing(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        reopened = store.reopen(VERSION)

        assert reopened is False
        assert operations_of(recorded_requests) == [GET_ITEM]
        assert stored_items(table) == []

    def test_a_condition_refused_after_the_read_reports_false(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine(store)
        quarantined = stored_item(table)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("get_item", {"Item": wire(quarantined)})
            stubber.add_client_error("update_item", CONDITION_FAILED)

            reopened = store.reopen(VERSION)

            stubber.assert_no_pending_responses()
        assert reopened is False

    @pytest.mark.parametrize("failing", ["get_item", "update_item"])
    def test_a_throttled_request_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore, failing: str
    ) -> None:
        quarantine(store)
        quarantined = stored_item(table)
        with Stubber(table.meta.client) as stubber:
            if failing == "update_item":
                stubber.add_response("get_item", {"Item": wire(quarantined)})
            stubber.add_client_error(failing, THROTTLING)

            with pytest.raises(ClientError) as raised:
                store.reopen(VERSION)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    @pytest.mark.parametrize("corrupt_table", CORRUPT_TABLES)
    def test_a_quarantine_with_a_corrupt_table_is_reported_with_its_keys_and_not_updated(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        corrupt_table: TableAttributeValueTypeDef,
    ) -> None:
        quarantine(store)
        corrupted = {**stored_item(table), "table": corrupt_table}
        table.put_item(Item=corrupted)
        recorded_requests.clear()

        with pytest.raises(StateError) as raised:
            store.reopen(VERSION)

        assert location_of(corrupted) in str(raised.value)
        assert operations_of(recorded_requests) == [GET_ITEM]
        assert stored_item(table) == corrupted

    def test_the_read_projects_the_reserved_words_it_needs_through_placeholders(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        quarantine(store)
        recorded_requests.clear()

        store.reopen(VERSION)

        parameters = recorded_requests[0].parameters
        projection = parameters["ProjectionExpression"]
        names = parameters["ExpressionAttributeNames"]
        assert isinstance(projection, str)
        assert isinstance(names, dict)
        projected = [part.strip() for part in projection.split(",")]
        assert {part for part in projected if not part.startswith("#")} <= {"pk", "sk"}
        assert set(names) == set(NAME_PLACEHOLDER.findall(projection))
        assert {names.get(part, part) for part in projected} >= {
            "pk",
            "sk",
            "status",
            "table",
        }


class TestDynamoReceiptStoreReopenedIndexing:
    @pytest.mark.parametrize("version", REOPENED_VERSIONS)
    @pytest.mark.parametrize("reopened_in", REOPENED_IN)
    def test_a_reopened_object_keeps_its_table_and_sort_key_and_is_indexed_as_reopened(
        self,
        table: Table,
        store: DynamoReceiptStore,
        version: ObjectVersion,
        reopened_in: TableRef,
    ) -> None:
        quarantine_and_reopen(store, version, reopened_in)

        item = stored_item(table, version)

        assert item["status"] == "processing"
        assert item["table"] == reopened_in.qualified_name
        assert index_attributes(item) == {
            "gsi1pk": reopened_partition(reopened_in),
            "gsi1sk": index_sort_key(COMPLETED_AT_TEXT, version.key),
        }

    @pytest.mark.parametrize("version", REOPENED_VERSIONS)
    def test_reopening_removes_everything_else_a_completion_left_behind(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        quarantine_with_every_detail(store, version)
        before = stored_item(table, version)
        assert set(LEFT_BY_A_FULL_COMPLETION) <= set(before)

        store.reopen(version)

        after = stored_item(table, version)
        assert not set(REMOVED_BY_A_REOPEN) & set(after)
        assert stored_metadata(after) == stored_metadata(before)

    def test_reopening_a_quarantine_without_a_table_leaves_no_table_and_no_index(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine_without_a_table_and_reopen(store)

        item = stored_item(table)

        assert item["status"] == "processing"
        assert not set(TABLE_AND_INDEX) & set(item)

    def test_a_reopened_object_without_a_table_is_listed_for_no_table(
        self, store: DynamoReceiptStore
    ) -> None:
        quarantine_without_a_table_and_reopen(store)

        assert store.reopened_for_table(INVENTORY) == ()
        assert store.reopened_for_table(RATES) == ()

    @pytest.mark.parametrize("operate", OPERATIONS_AFTER_A_REOPEN)
    def test_claiming_staging_and_releasing_keep_the_table_and_the_reopened_index(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        operate: AfterReopen,
    ) -> None:
        quarantine_and_reopen(store)

        operate(store, clock)

        item = stored_item(table)
        assert kept_table_and_index(item) == REOPENED_TABLE_AND_INDEX
        assert EXPIRY not in item

    @pytest.mark.parametrize("operate", OPERATIONS_AFTER_A_REOPEN)
    def test_a_reopened_object_stays_listed_as_reopened_while_it_is_worked_on(
        self,
        clock: ManualClock,
        store: DynamoReceiptStore,
        operate: AfterReopen,
    ) -> None:
        quarantine_and_reopen(store)

        operate(store, clock)

        assert store.reopened_for_table(INVENTORY) == (VERSION,)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_completing_a_reopened_object_replaces_the_reopened_index_with_the_final_one(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        status: ReceiptStatus,
    ) -> None:
        quarantine_and_reopen(store)
        clock.advance(COMPLETION_DELAY)

        complete_for_table(store, VERSION, status)

        item = stored_item(table)
        assert item["table"] == INVENTORY.qualified_name
        assert index_attributes(item) == {
            "gsi1pk": f"TABLE#example_db.inventory#{status.value}",
            "gsi1sk": index_sort_key(COMPLETION_DELAY_TEXT, KEY),
        }

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_completed_object_is_no_longer_listed_as_reopened(
        self, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        quarantine_and_reopen(store)

        complete_for_table(store, VERSION, status)

        assert store.reopened_for_table(INVENTORY) == ()

    def test_completing_a_reopened_object_under_another_table_moves_its_table_and_index(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine_and_reopen(store)

        complete_for_table(store, VERSION, ReceiptStatus.COMMITTED, RATES)

        item = stored_item(table)
        assert item["table"] == RATES.qualified_name
        assert item["gsi1pk"] == "TABLE#example_db.rates#committed"

    def test_an_object_completed_under_another_table_is_listed_as_reopened_for_neither(
        self, store: DynamoReceiptStore
    ) -> None:
        quarantine_and_reopen(store)

        complete_for_table(store, VERSION, ReceiptStatus.COMMITTED, RATES)

        assert store.reopened_for_table(INVENTORY) == ()
        assert store.reopened_for_table(RATES) == ()

    def test_a_completion_without_a_table_removes_the_table_and_index_of_a_reopened_object(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine_and_reopen(store)
        assert kept_table_and_index(stored_item(table)) == REOPENED_TABLE_AND_INDEX

        store.complete(acquired_claim(store), Receipt(VERSION, ReceiptStatus.COMMITTED))

        item = stored_item(table)
        assert item["status"] == "committed"
        assert not set(TABLE_AND_INDEX) & set(item)

    def test_a_reopened_object_quarantined_again_without_a_table_is_reopened_with_no_table_and_no_index(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine_and_reopen(store)
        assert kept_table_and_index(stored_item(table)) == REOPENED_TABLE_AND_INDEX
        store.complete(
            acquired_claim(store), Receipt(VERSION, ReceiptStatus.QUARANTINED)
        )
        assert not set(TABLE_AND_INDEX) & set(stored_item(table))

        reopened = store.reopen(VERSION)

        item = stored_item(table)
        assert reopened is True
        assert item["status"] == "processing"
        assert not set(TABLE_AND_INDEX) & set(item)
        assert store.reopened_for_table(INVENTORY) == ()

    def test_an_object_completed_without_a_table_is_no_longer_listed_as_reopened(
        self, store: DynamoReceiptStore
    ) -> None:
        quarantine_and_reopen(store)

        store.complete(acquired_claim(store), Receipt(VERSION, ReceiptStatus.COMMITTED))

        assert store.reopened_for_table(INVENTORY) == ()


class TestDynamoReceiptStoreReopenRaces:
    @pytest.mark.parametrize("race", TABLEFUL_RACES)
    def test_a_quarantine_replaced_between_the_read_and_the_update_is_not_reopened(
        self, table: Table, store: DynamoReceiptStore, race: RequestedChange
    ) -> None:
        quarantine(store)
        racing = race(stored_item(table))
        replace_before_the_update(table, racing)

        reopened = store.reopen(VERSION)

        assert reopened is False
        assert stored_item(table) == racing

    def test_a_tableless_quarantine_given_a_table_between_the_read_and_the_update_is_not_reopened(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_for_table(store, VERSION, ReceiptStatus.QUARANTINED, None)
        racing = requarantined_under_a_table(stored_item(table))
        replace_before_the_update(table, racing)

        reopened = store.reopen(VERSION)

        assert reopened is False
        assert stored_item(table) == racing

    def test_a_quarantine_rewritten_under_the_same_table_between_the_read_and_the_update_is_still_reopened(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine(store)
        racing = requarantined_later_under_the_same_table(stored_item(table))
        replace_before_the_update(table, racing)

        reopened = store.reopen(VERSION)

        item = stored_item(table)
        assert reopened is True
        assert item["status"] == "processing"
        assert item["table"] == INVENTORY.qualified_name
        assert item["gsi1pk"] == reopened_partition(INVENTORY)

    @pytest.mark.parametrize(
        "quarantined_in", [INVENTORY, None], ids=["with-a-table", "without-a-table"]
    )
    def test_a_quarantine_deleted_between_the_read_and_the_update_is_not_recreated(
        self, table: Table, store: DynamoReceiptStore, quarantined_in: TableRef | None
    ) -> None:
        complete_for_table(store, VERSION, ReceiptStatus.QUARANTINED, quarantined_in)
        delete_before_the_update(table, VERSION)

        reopened = store.reopen(VERSION)

        assert reopened is False
        assert stored_items(table) == []


class TestDynamoReceiptStoreReopenedListingRequests:
    def test_a_paginated_listing_queries_the_status_index_of_the_reopened_partition(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        items = reopened_items(
            table, store, [v for page in PAGES_OF_REOPENED_VERSIONS for v in page]
        )
        pages = [items[:2], items[2:4], items[4:]]
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            stub_pages(stubber, pages)

            store.reopened_for_table(INVENTORY)

            stubber.assert_no_pending_responses()

        assert operations_of(recorded_requests) == [QUERY, QUERY, QUERY]
        assert [pinned_query_parameters(request) for request in recorded_requests] == [
            REOPENED_QUERY,
            {**REOPENED_QUERY, "ExclusiveStartKey": last_key_of(pages[0][-1])},
            {**REOPENED_QUERY, "ExclusiveStartKey": last_key_of(pages[1][-1])},
        ]
        assert all(
            request.parameters.get("ConsistentRead") is not True
            for request in recorded_requests
        )

    def test_the_versions_of_every_page_come_back_sorted_by_object_and_generation(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        versions = [v for page in PAGES_OF_REOPENED_VERSIONS for v in page]
        items = reopened_items(table, store, versions)
        pages = [items[:2], items[2:4], items[4:]]
        assert versions != in_listing_order(versions)
        with Stubber(table.meta.client) as stubber:
            stub_pages(stubber, pages)

            listed = store.reopened_for_table(INVENTORY)

            stubber.assert_no_pending_responses()

        assert listed == tuple(in_listing_order(versions))

    def test_an_empty_partition_is_listed_with_one_query(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([]))

            listed = store.reopened_for_table(INVENTORY)

            stubber.assert_no_pending_responses()

        assert listed == ()

    def test_each_page_resumes_from_the_last_evaluated_key_exactly_as_the_index_returned_it(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        first, second = reopened_items(table, store, [VERSION, OTHER_KEY_VERSION])
        index_key = {name: first[name] for name in ("pk", "sk", "gsi1pk", "gsi1sk")}
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query", {**query_page([first]), "LastEvaluatedKey": wire(index_key)}
            )
            stubber.add_response("query", query_page([second]))

            store.reopened_for_table(INVENTORY)

            stubber.assert_no_pending_responses()

        assert recorded_requests[1].parameters["ExclusiveStartKey"] == index_key


class TestDynamoReceiptStoreReopenedListing:
    def test_the_reopened_version_is_the_one_that_was_claimed_not_the_one_completed(
        self, store: DynamoReceiptStore
    ) -> None:
        claim_of_the_sequenced_version = acquired_claim(store, SEQUENCED_VERSION)
        store.complete(
            claim_of_the_sequenced_version,
            Receipt(VERSION, ReceiptStatus.QUARANTINED, table=INVENTORY),
        )
        store.reopen(VERSION)

        listed = store.reopened_for_table(INVENTORY)

        assert [version.sequencer for version in listed] == [
            SEQUENCED_VERSION.sequencer
        ]

    @pytest.mark.parametrize("corrupt", CORRUPT_CLAIMED_OBJECTS)
    def test_a_reopened_object_with_a_corrupt_claimed_object_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, corrupt: RequestedChange
    ) -> None:
        quarantine_and_reopen(store)
        corrupted = corrupt(stored_item(table))
        table.put_item(Item=corrupted)

        with pytest.raises(StateError) as raised:
            store.reopened_for_table(INVENTORY)

        assert location_of(corrupted) in str(raised.value)

    def test_objects_whose_buckets_and_keys_share_prefixes_are_listed_by_uri_text(
        self, store: DynamoReceiptStore
    ) -> None:
        for version in VERSIONS_UNDER_SHARED_PREFIXES:
            quarantine_and_reopen(store, version)

        listed = store.reopened_for_table(INVENTORY)

        assert listed == tuple(ORDERED_BY_URI_TEXT)
