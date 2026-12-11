from collections.abc import Iterator, Mapping
from decimal import Decimal

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from botocore.model import OperationModel
from botocore.stub import Stubber
from crawlio.adapters.aws.dynamo_expressions import RequestExpressions
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.counts import RecordCount
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef, TableRef
from crawlio.domain.state import ObjectReceipts, Receipt, ReceiptStatus, StateError
from crawlio.ports.receipt_store import ReceiptStore
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table
from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef

from ...contracts.receipt_store_contract import (
    CHECKSUM,
    CLAIMABLE_STATES,
    FORGED_TOKEN,
    IN_FLIGHT_GENERATION_STATES,
    INVENTORY,
    INVENTORY_IN_OTHER_DATABASE,
    KEY,
    LEASE,
    OTHER_OBJECT_KEYS,
    PARTITION,
    RATES,
    REWRITTEN_VERSION,
    SAME_OBJECT_VERSIONS,
    SEQUENCED_VERSION,
    START,
    TYPED_VERSIONS,
    VERSION,
    VERSION_ID,
    InFlightState,
    acquired_claim,
    complete_for_table,
    exact_forms,
    take_over,
)
from .test_dynamo_receipt_store import (
    COMPLETED_AT_TEXT,
    FINAL_STATUSES,
    FULLY_DESCRIBED_VERSION,
    LIVE_STATUSES,
    MONTHLY_PARTITION,
    THROTTLING,
    RawItem,
    RecordedRequest,
    StoredItem,
    create_objects_table,
    index_sort_key,
    item_key,
    location_of,
    milliseconds_since_epoch,
    object_partition_key,
    operations_of,
    quarantine_with_every_detail,
    query_page,
    raw_item,
    stored_items,
    without_attribute,
)

THIRD_VERSION = ObjectVersion(KEY, 3072, "etag-3")
REPLACING_VERSION = ObjectVersion(KEY, 4096, "etag-9", version_id=VERSION_ID)
STORED_KEY_NAMES = ("pk", "sk")
PINNED_QUERY_PARAMETERS = (
    "KeyConditionExpression",
    "ExpressionAttributeNames",
    "ExpressionAttributeValues",
    "ConsistentRead",
    "ExclusiveStartKey",
)
CLAIMED_OBJECT = "claimedObject"
OBJECT_ATTRIBUTE_NAMES = (
    "bucket",
    "key",
    "size",
    "etag",
    "sequencer",
    "versionId",
    "checksumSha256",
    "checksumType",
)
PARTITION_DETAIL_NAMES = ("partition", "partitionKeys", "partitionTable")
PARTITION_ATTRIBUTE_NAMES = ("table", *PARTITION_DETAIL_NAMES)
LEASE_STATES = [
    pytest.param(
        {"token": FORGED_TOKEN, "leaseUntil": milliseconds_since_epoch(START + LEASE)},
        id="live-lease",
    ),
    pytest.param(
        {"token": FORGED_TOKEN, "leaseUntil": milliseconds_since_epoch(START - LEASE)},
        id="expired-lease",
    ),
    pytest.param({}, id="released-claim"),
]
QUERIED_KEYS = [pytest.param(KEY, id="the-object"), *OTHER_OBJECT_KEYS]


def object_attributes(
    version: ObjectVersion,
) -> dict[str, TableAttributeValueTypeDef]:
    attributes: dict[str, TableAttributeValueTypeDef] = {
        "bucket": version.key.bucket,
        "key": version.key.key,
        "size": version.size,
        "etag": version.etag,
    }
    if version.sequencer is not None:
        attributes["sequencer"] = version.sequencer
    if version.version_id is not None:
        attributes["versionId"] = version.version_id
    if version.checksum is not None:
        attributes["checksumSha256"] = version.checksum.sha256
        attributes["checksumType"] = version.checksum.checksum_type.value

    return attributes


def claimed_item(
    version: ObjectVersion, **attributes: TableAttributeValueTypeDef
) -> StoredItem:
    return {
        **item_key(version),
        **object_attributes(version),
        "status": ReceiptStatus.PROCESSING.value,
        CLAIMED_OBJECT: object_attributes(version),
        **attributes,
    }


def stored_attributes(item: RawItem, names: tuple[str, ...]) -> dict[str, object]:
    return {name: item[name] for name in names if name in item}


def stored_object_attributes(item: RawItem) -> dict[str, object]:
    return stored_attributes(item, OBJECT_ATTRIBUTE_NAMES)


def stored_partition_attributes(item: RawItem) -> dict[str, object]:
    return stored_attributes(item, PARTITION_ATTRIBUTE_NAMES)


def stored_partition_details(item: RawItem) -> dict[str, object]:
    return stored_attributes(item, PARTITION_DETAIL_NAMES)


def claimed_object_of(table: Table, version: ObjectVersion) -> object:
    return raw_item(table, version).get(CLAIMED_OBJECT)


def attribute_names_of(request: RecordedRequest) -> list[object]:
    names = request.parameters["ExpressionAttributeNames"]
    assert isinstance(names, dict)

    return list(names.values())


def tableless_final_item(**attributes: TableAttributeValueTypeDef) -> StoredItem:
    return claimed_item(
        VERSION,
        status=ReceiptStatus.COMMITTED.value,
        updatedAt=COMPLETED_AT_TEXT,
        **attributes,
    )


def complete_as(
    store: DynamoReceiptStore,
    held: ObjectVersion,
    completed: ObjectVersion,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
) -> None:
    claim = acquired_claim(store, held)
    store.complete(claim, Receipt(completed, status, table=INVENTORY))


def finalized_item(
    version: ObjectVersion,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    **attributes: TableAttributeValueTypeDef,
) -> StoredItem:
    return claimed_item(
        version,
        status=status.value,
        updatedAt=COMPLETED_AT_TEXT,
        table=INVENTORY.qualified_name,
        gsi1pk=f"TABLE#{INVENTORY.qualified_name}#{status.value}",
        gsi1sk=index_sort_key(COMPLETED_AT_TEXT, version.key),
        **attributes,
    )


def last_key_of(item: StoredItem) -> dict[str, TableAttributeValueTypeDef]:
    return {name: item[name] for name in STORED_KEY_NAMES}


def object_query_parameters(key: ObjectKey) -> dict[str, object]:
    expressions = RequestExpressions()
    condition = expressions.key_condition(Key("pk").eq(object_partition_key(key)))

    return {
        "KeyConditionExpression": condition,
        "ExpressionAttributeNames": expressions.names,
        "ExpressionAttributeValues": expressions.values,
        "ConsistentRead": True,
    }


def pinned_query_parameters(request: RecordedRequest) -> dict[str, object]:
    return {
        name: value
        for name, value in request.parameters.items()
        if name in PINNED_QUERY_PARAMETERS
    }


def final_receipt(
    version: ObjectVersion, status: ReceiptStatus = ReceiptStatus.COMMITTED
) -> Receipt:
    return Receipt(version, status, table=INVENTORY, completed_at=START)


def leave_completed(
    receipt_store: ReceiptStore, _clock: ManualClock, version: ObjectVersion
) -> None:
    complete_for_table(receipt_store, version)


def corrupted(item: StoredItem, **attributes: TableAttributeValueTypeDef) -> StoredItem:
    return {**item, **attributes}


def with_claimed_object(
    item: StoredItem, claimed_object: TableAttributeValueTypeDef
) -> StoredItem:
    return {**item, CLAIMED_OBJECT: claimed_object}


FINAL_ITEM = finalized_item(VERSION)
IN_FLIGHT_ITEM = claimed_item(
    VERSION, token=FORGED_TOKEN, leaseUntil=milliseconds_since_epoch(START + LEASE)
)
BASE_ITEMS = [
    pytest.param(FINAL_ITEM, id="final"),
    pytest.param(IN_FLIGHT_ITEM, id="in-flight"),
]
REQUIRED_FINAL_ATTRIBUTES = ("bucket", "key", "size", "etag", "status", "updatedAt")
REQUIRED_OBJECT_ATTRIBUTES = ("bucket", "key", "size", "etag")
MISSING_ATTRIBUTE_ITEMS = [
    *[
        pytest.param(without_attribute(FINAL_ITEM, name), id=f"final-without-{name}")
        for name in REQUIRED_FINAL_ATTRIBUTES
    ],
    pytest.param(
        without_attribute(IN_FLIGHT_ITEM, "status"), id="in-flight-without-status"
    ),
    *[
        pytest.param(
            with_claimed_object(
                IN_FLIGHT_ITEM, without_attribute(object_attributes(VERSION), name)
            ),
            id=f"in-flight-claimed-object-without-{name}",
        )
        for name in REQUIRED_OBJECT_ATTRIBUTES
    ],
]
MALFORMED_OBJECT_ATTRIBUTES = [
    pytest.param({"size": "1024"}, id="size-as-text"),
    pytest.param({"size": True}, id="size-as-boolean"),
    pytest.param({"size": Decimal(-1)}, id="negative-size"),
    pytest.param({"size": Decimal("1.5")}, id="fractional-size"),
    pytest.param({"etag": " "}, id="blank-etag"),
    pytest.param({"versionId": " "}, id="blank-version-id"),
    pytest.param({"sequencer": 7}, id="sequencer-as-number"),
    pytest.param(
        {"checksumSha256": CHECKSUM.sha256, "checksumType": "CRC32"},
        id="unknown-checksum-type",
    ),
    pytest.param({"checksumSha256": CHECKSUM.sha256}, id="checksum-without-a-type"),
]
MALFORMED_ITEM_ATTRIBUTES = [
    pytest.param({"status": "vanished"}, id="unknown-status"),
    pytest.param({"status": 7}, id="status-as-number"),
    pytest.param({"sk": "e:etag-2"}, id="sort-key-of-another-etag"),
    pytest.param({"sk": "etag-1"}, id="sort-key-without-a-generation-type"),
    pytest.param({"sk": f"v:{VERSION_ID}"}, id="sort-key-of-a-version-id"),
]
MALFORMED_CLAIMED_OBJECTS = [
    pytest.param("claimed", id="text"),
    pytest.param(7, id="number"),
    pytest.param([object_attributes(VERSION)], id="list"),
    pytest.param({}, id="empty-map"),
]
PARTITIONED: StoredItem = {"partition": "2026", "partitionKeys": ["year"]}
RATES_PARTITION = PartitionRef(RATES, ("year",), ("2026",))
PARTITION_RECEIPTS = [
    pytest.param(
        INVENTORY,
        PARTITION,
        {
            "table": "example_db.inventory",
            "partition": "2026",
            "partitionKeys": ["year"],
            "partitionTable": "example_db.inventory",
        },
        id="table-and-partition",
    ),
    pytest.param(
        INVENTORY,
        MONTHLY_PARTITION,
        {
            "table": "example_db.inventory",
            "partition": "2026/10",
            "partitionKeys": ["year", "month"],
            "partitionTable": "example_db.inventory",
        },
        id="table-and-partition-with-two-keys",
    ),
    pytest.param(
        None,
        PARTITION,
        {
            "partition": "2026",
            "partitionKeys": ["year"],
            "partitionTable": "example_db.inventory",
        },
        id="partition-without-a-table",
    ),
    pytest.param(
        None,
        RATES_PARTITION,
        {
            "partition": "2026",
            "partitionKeys": ["year"],
            "partitionTable": "example_db.rates",
        },
        id="partition-of-another-table-without-a-table",
    ),
    pytest.param(
        INVENTORY,
        None,
        {"table": "example_db.inventory"},
        id="table-without-a-partition",
    ),
    pytest.param(None, None, {}, id="neither-table-nor-partition"),
]
PARTITIONED_FINAL_ITEMS = [
    pytest.param(corrupted(FINAL_ITEM, **PARTITIONED), id="with-a-table"),
    pytest.param(tableless_final_item(**PARTITIONED), id="without-a-table"),
]
UNREADABLE_PARTITION_TABLES = [
    pytest.param("inventory", id="without-a-database"),
    pytest.param(" ", id="blank"),
    pytest.param(7, id="as-number"),
]
MISMATCHED_PARTITION_TABLES = [
    pytest.param(RATES, id="another-table"),
    pytest.param(INVENTORY_IN_OTHER_DATABASE, id="same-name-in-another-database"),
]
MALFORMED_FINAL_ATTRIBUTES = [
    pytest.param({"updatedAt": "yesterday"}, id="unreadable-completion-time"),
    pytest.param({"updatedAt": 7}, id="completion-time-as-number"),
    pytest.param({"table": "inventory"}, id="table-without-a-database"),
    pytest.param(
        {"partition": "2026", "partitionTable": INVENTORY.qualified_name},
        id="partition-without-key-names",
    ),
    pytest.param(
        {
            "partition": "2026",
            "partitionKeys": "year",
            "partitionTable": INVENTORY.qualified_name,
        },
        id="key-names-as-text",
    ),
    pytest.param(
        {
            "partition": "2026",
            "partitionKeys": ["year", "month"],
            "partitionTable": INVENTORY.qualified_name,
        },
        id="more-key-names-than-values",
    ),
    pytest.param({"recordCount": 5}, id="record-count-without-quality"),
    pytest.param(
        {"recordCount": Decimal("1.5"), "recordCountQuality": "exact"},
        id="fractional-record-count",
    ),
    pytest.param({"recordCountQuality": "guessed"}, id="unknown-count-quality"),
]
ITEMS_OF_ANOTHER_OBJECT = [
    pytest.param(
        corrupted(FINAL_ITEM, bucket="other-lake"), id="final-of-another-bucket"
    ),
    pytest.param(corrupted(FINAL_ITEM, key="other.parquet"), id="final-of-another-key"),
    pytest.param(
        with_claimed_object(
            IN_FLIGHT_ITEM, {**object_attributes(VERSION), "bucket": "other-lake"}
        ),
        id="in-flight-of-another-bucket",
    ),
    pytest.param(
        with_claimed_object(
            IN_FLIGHT_ITEM, {**object_attributes(VERSION), "key": "other.parquet"}
        ),
        id="in-flight-of-another-key",
    ),
]
STATES_BEFORE_A_LOOKUP = [
    *IN_FLIGHT_GENERATION_STATES,
    pytest.param(leave_completed, id="completed"),
]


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


class TestDynamoReceiptObjectLookupRequests:
    def test_a_lookup_is_one_query_and_nothing_else(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_for_table(store, VERSION)
        complete_for_table(store, REWRITTEN_VERSION)
        recorded_requests.clear()

        store.receipts_for_object(KEY)

        assert operations_of(recorded_requests) == ["Query"]

    def test_an_unknown_object_costs_one_query(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        reported = store.receipts_for_object(KEY)

        assert reported == ObjectReceipts()
        assert operations_of(recorded_requests) == ["Query"]

    @pytest.mark.parametrize("key", QUERIED_KEYS)
    def test_the_query_is_keyed_on_the_partition_of_the_object_alone(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        key: ObjectKey,
    ) -> None:
        store.receipts_for_object(key)

        [request] = recorded_requests
        assert pinned_query_parameters(request) == object_query_parameters(key)
        assert "IndexName" not in request.parameters
        assert "FilterExpression" not in request.parameters

    def test_the_query_reads_consistently(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        store.receipts_for_object(KEY)

        [request] = recorded_requests
        assert request.parameters["ConsistentRead"] is True

    def test_a_lookup_follows_the_last_evaluated_key_until_it_is_exhausted(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        first = finalized_item(REWRITTEN_VERSION)
        skipped = finalized_item(THIRD_VERSION)
        last = claimed_item(VERSION)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            stubber.add_response("query", query_page([], continuation=skipped))
            stubber.add_response("query", query_page([last]))

            reported = store.receipts_for_object(KEY)

            stubber.assert_no_pending_responses()
        assert operations_of(recorded_requests) == ["Query"] * 3
        expected = object_query_parameters(KEY)
        assert [pinned_query_parameters(request) for request in recorded_requests] == [
            expected,
            {**expected, "ExclusiveStartKey": last_key_of(first)},
            {**expected, "ExclusiveStartKey": last_key_of(skipped)},
        ]
        assert reported == ObjectReceipts(
            final=(final_receipt(REWRITTEN_VERSION),), in_flight=(VERSION,)
        )

    def test_generations_on_different_pages_are_reported_in_generation_order(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        later = finalized_item(REWRITTEN_VERSION)
        earlier = finalized_item(VERSION)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([later], continuation=later))
            stubber.add_response("query", query_page([earlier]))

            reported = store.receipts_for_object(KEY)

            stubber.assert_no_pending_responses()
        assert reported == ObjectReceipts(
            final=(final_receipt(VERSION), final_receipt(REWRITTEN_VERSION))
        )

    def test_a_lookup_that_finds_nothing_on_any_page_reports_an_unknown_object(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        stored = finalized_item(VERSION)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([], continuation=stored))
            stubber.add_response("query", query_page([]))

            reported = store.receipts_for_object(KEY)

            stubber.assert_no_pending_responses()
        assert reported == ObjectReceipts()


class TestDynamoReceiptObjectLookupFinalItems:
    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_final_item_is_reported_as_the_table_listing_reports_it(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        table.put_item(Item=finalized_item(VERSION, status))

        reported = store.receipts_for_object(KEY)

        assert reported.final == tuple(store.receipts_for_table(INVENTORY, status))
        assert reported == ObjectReceipts(final=(final_receipt(VERSION, status),))

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_final_item_of_a_typed_version_is_reported_as_the_table_listing_reports_it(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        table.put_item(Item=finalized_item(version))

        reported = store.receipts_for_object(KEY)

        listed = tuple(store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED))
        assert reported.final == listed
        assert exact_forms(receipt.version for receipt in reported.final) == (
            exact_forms([version])
        )

    def test_a_final_item_with_every_detail_is_reported_as_the_table_listing_reports_it(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=finalized_item(
                VERSION,
                partition="2026/10",
                partitionKeys=["year", "month"],
                partitionTable=INVENTORY.qualified_name,
                fingerprint="fingerprint-1",
                recordCount=7,
                recordCountQuality="exact",
            )
        )

        reported = store.receipts_for_object(KEY)

        assert reported.final == tuple(
            store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)
        )
        assert reported == ObjectReceipts(
            final=(
                Receipt(
                    VERSION,
                    ReceiptStatus.COMMITTED,
                    MONTHLY_PARTITION,
                    "fingerprint-1",
                    RecordCount.exact(7),
                    INVENTORY,
                    START,
                ),
            )
        )


class TestDynamoReceiptObjectLookupInFlightItems:
    @pytest.mark.parametrize("lease", LEASE_STATES)
    @pytest.mark.parametrize("status", LIVE_STATUSES)
    def test_an_item_still_in_flight_is_reported_with_the_version_of_its_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        status: ReceiptStatus,
        lease: StoredItem,
    ) -> None:
        table.put_item(
            Item=claimed_item(FULLY_DESCRIBED_VERSION, status=status.value, **lease)
        )

        reported = store.receipts_for_object(KEY)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([FULLY_DESCRIBED_VERSION])

    def test_a_reopened_item_quarantined_with_every_detail_is_reported_in_flight(
        self, store: DynamoReceiptStore
    ) -> None:
        quarantine_with_every_detail(store, FULLY_DESCRIBED_VERSION)
        store.reopen(FULLY_DESCRIBED_VERSION)

        reported = store.receipts_for_object(KEY)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([FULLY_DESCRIBED_VERSION])

    def test_a_final_item_without_a_claimed_object_is_still_reported(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=without_attribute(FINAL_ITEM, CLAIMED_OBJECT))

        reported = store.receipts_for_object(KEY)

        assert reported == ObjectReceipts(final=(final_receipt(VERSION),))


class TestDynamoReceiptClaimedObject:
    @pytest.mark.parametrize(
        "version",
        [
            pytest.param(VERSION, id="etag"),
            pytest.param(SEQUENCED_VERSION, id="etag-with-a-sequencer"),
            pytest.param(FULLY_DESCRIBED_VERSION, id="every-typed-field"),
            *TYPED_VERSIONS,
        ],
    )
    def test_a_claim_stores_the_version_it_claims(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        acquired_claim(store, version)

        assert claimed_object_of(table, version) == object_attributes(version)

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_claim_after_a_takeover_replaces_the_stored_version(
        self,
        table: Table,
        store: DynamoReceiptStore,
        clock: ManualClock,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        take_over(store, clock, held, observed)

        assert claimed_object_of(table, observed) == object_attributes(observed)

    @pytest.mark.parametrize("state", CLAIMABLE_STATES)
    def test_a_claim_on_a_claimable_item_replaces_the_stored_version(
        self,
        table: Table,
        store: DynamoReceiptStore,
        clock: ManualClock,
        state: InFlightState,
    ) -> None:
        state(store, clock, FULLY_DESCRIBED_VERSION)

        acquired_claim(store, REPLACING_VERSION)

        stored = claimed_object_of(table, REPLACING_VERSION)
        assert stored == object_attributes(REPLACING_VERSION)

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_completion_leaves_the_claimed_version_and_stores_the_receipt_version(
        self,
        table: Table,
        store: DynamoReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        complete_as(store, held, completed)

        item = raw_item(table, held)
        assert item.get(CLAIMED_OBJECT) == object_attributes(held)
        assert stored_object_attributes(item) == object_attributes(completed)

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_reopen_given_the_completed_version_still_reports_the_claimed_version(
        self,
        table: Table,
        store: DynamoReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        complete_as(store, held, completed, ReceiptStatus.QUARANTINED)
        stored_before = stored_object_attributes(raw_item(table, held))

        store.reopen(completed)

        reported = store.receipts_for_object(KEY)
        item = raw_item(table, held)
        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([held])
        assert item.get(CLAIMED_OBJECT) == object_attributes(held)
        assert stored_object_attributes(item) == stored_before

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_reopen_reads_then_updates_once_without_naming_the_claimed_version(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        complete_as(store, held, completed, ReceiptStatus.QUARANTINED)
        recorded_requests.clear()

        reopened = store.reopen(completed)

        assert reopened is True
        assert operations_of(recorded_requests) == ["GetItem", "UpdateItem"]
        assert CLAIMED_OBJECT not in attribute_names_of(recorded_requests[1])


class TestDynamoReceiptPartitionTable:
    @pytest.mark.parametrize(
        ("receipt_table", "partition", "expected"), PARTITION_RECEIPTS
    )
    def test_a_completion_stores_the_partition_table_whenever_it_stores_the_partition(
        self,
        table: Table,
        store: DynamoReceiptStore,
        receipt_table: TableRef | None,
        partition: PartitionRef | None,
        expected: Mapping[str, object],
    ) -> None:
        receipt = Receipt(
            VERSION, ReceiptStatus.COMMITTED, partition, table=receipt_table
        )

        store.complete(acquired_claim(store), receipt)

        assert stored_partition_attributes(raw_item(table)) == expected

    @pytest.mark.parametrize("receipt_table", [INVENTORY, None])
    def test_reopening_removes_the_partition_table_with_the_partition(
        self,
        table: Table,
        store: DynamoReceiptStore,
        receipt_table: TableRef | None,
    ) -> None:
        receipt = Receipt(
            VERSION, ReceiptStatus.QUARANTINED, PARTITION, table=receipt_table
        )
        store.complete(acquired_claim(store), receipt)

        store.reopen(VERSION)

        assert stored_partition_details(raw_item(table)) == {}

    def test_a_final_item_without_a_table_reports_the_partition_of_its_stored_table(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=tableless_final_item(
                **PARTITIONED, partitionTable=RATES.qualified_name
            )
        )

        reported = store.receipts_for_object(KEY)

        assert reported == ObjectReceipts(
            final=(
                Receipt(
                    VERSION,
                    ReceiptStatus.COMMITTED,
                    RATES_PARTITION,
                    completed_at=START,
                ),
            )
        )

    @pytest.mark.parametrize("item", PARTITIONED_FINAL_ITEMS)
    def test_a_partition_without_a_partition_table_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("partition_table", UNREADABLE_PARTITION_TABLES)
    @pytest.mark.parametrize("item", PARTITIONED_FINAL_ITEMS)
    def test_an_unreadable_partition_table_is_reported_with_its_keys(
        self,
        table: Table,
        store: DynamoReceiptStore,
        item: StoredItem,
        partition_table: TableAttributeValueTypeDef,
    ) -> None:
        corrupt = corrupted(item, partitionTable=partition_table)
        table.put_item(Item=corrupt)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(corrupt) in str(raised.value)

    @pytest.mark.parametrize("partition_table", MISMATCHED_PARTITION_TABLES)
    def test_a_partition_table_that_differs_from_the_table_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, partition_table: TableRef
    ) -> None:
        item = corrupted(
            FINAL_ITEM, **PARTITIONED, partitionTable=partition_table.qualified_name
        )
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)


class TestDynamoReceiptObjectLookupCorruptItems:
    @pytest.mark.parametrize("item", MISSING_ATTRIBUTE_ITEMS)
    def test_an_item_missing_an_attribute_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("status", LIVE_STATUSES)
    def test_a_live_item_without_a_claimed_object_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        item = without_attribute(
            claimed_item(VERSION, status=status.value), CLAIMED_OBJECT
        )
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("claimed_object", MALFORMED_CLAIMED_OBJECTS)
    def test_a_live_item_with_an_unreadable_claimed_object_is_reported_with_its_keys(
        self,
        table: Table,
        store: DynamoReceiptStore,
        claimed_object: TableAttributeValueTypeDef,
    ) -> None:
        item = with_claimed_object(IN_FLIGHT_ITEM, claimed_object)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("attributes", MALFORMED_OBJECT_ATTRIBUTES)
    def test_a_live_item_with_a_malformed_claimed_object_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, attributes: StoredItem
    ) -> None:
        item = with_claimed_object(
            IN_FLIGHT_ITEM, {**object_attributes(VERSION), **attributes}
        )
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("attributes", MALFORMED_OBJECT_ATTRIBUTES)
    def test_a_final_item_with_a_malformed_attribute_of_its_version_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, attributes: StoredItem
    ) -> None:
        item = corrupted(FINAL_ITEM, **attributes)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("attributes", MALFORMED_ITEM_ATTRIBUTES)
    @pytest.mark.parametrize("base", BASE_ITEMS)
    def test_an_item_with_a_malformed_status_or_sort_key_is_reported_with_its_keys(
        self,
        table: Table,
        store: DynamoReceiptStore,
        base: StoredItem,
        attributes: StoredItem,
    ) -> None:
        item = corrupted(base, **attributes)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("item", ITEMS_OF_ANOTHER_OBJECT)
    def test_an_item_of_another_object_under_this_partition_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("attributes", MALFORMED_FINAL_ATTRIBUTES)
    def test_a_final_item_with_a_malformed_attribute_is_reported_with_its_keys(
        self, table: Table, store: DynamoReceiptStore, attributes: StoredItem
    ) -> None:
        item = corrupted(FINAL_ITEM, **attributes)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert location_of(item) in str(raised.value)

    def test_one_corrupt_item_among_valid_ones_fails_the_whole_lookup(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=finalized_item(VERSION))
        table.put_item(Item=claimed_item(THIRD_VERSION))
        table.put_item(
            Item=without_attribute(finalized_item(REWRITTEN_VERSION), "size")
        )

        with pytest.raises(StateError):
            store.receipts_for_object(KEY)

    def test_a_corrupt_item_on_a_later_page_fails_the_whole_lookup(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        valid = finalized_item(VERSION)
        corrupt = without_attribute(finalized_item(REWRITTEN_VERSION), "etag")
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([valid], continuation=valid))
            stubber.add_response("query", query_page([corrupt]))

            with pytest.raises(StateError) as raised:
                store.receipts_for_object(KEY)

        assert location_of(corrupt) in str(raised.value)


class TestDynamoReceiptObjectLookupInfrastructureFailures:
    def test_a_throttled_query_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error("query", THROTTLING)

            with pytest.raises(ClientError) as raised:
                store.receipts_for_object(KEY)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    def test_a_throttled_later_page_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        first = finalized_item(VERSION)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            stubber.add_client_error("query", THROTTLING)

            with pytest.raises(ClientError) as raised:
                store.receipts_for_object(KEY)

        assert raised.value.response["Error"]["Code"] == THROTTLING


class TestDynamoReceiptObjectLookupWithoutSideEffects:
    @pytest.mark.parametrize("state", STATES_BEFORE_A_LOOKUP)
    def test_a_lookup_writes_nothing(
        self,
        table: Table,
        store: DynamoReceiptStore,
        clock: ManualClock,
        recorded_requests: list[RecordedRequest],
        state: InFlightState,
    ) -> None:
        state(store, clock, VERSION)
        stored_before = stored_items(table)
        recorded_requests.clear()

        store.receipts_for_object(KEY)

        assert operations_of(recorded_requests) == ["Query"]
        assert stored_items(table) == stored_before
