import json
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal

import boto3
import pytest
from botocore.model import OperationModel
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.counts import RecordCount
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef
from crawlio.domain.state import (
    Claim,
    ClaimStatus,
    ObjectReceipts,
    Receipt,
    ReceiptStatus,
    StateError,
)
from crawlio.ports.receipt_store import ReceiptStore, StagedEnvelopesTooLarge
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table
from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef

from ...contracts.receipt_store_contract import (
    BUCKET,
    CHECKSUM,
    EXACT_COUNT,
    FINAL_RECEIPTS,
    FINGERPRINT,
    INDEPENDENT_VERSIONS,
    INTENDED_RECEIPT,
    INVENTORY,
    INVENTORY_IN_OTHER_DATABASE,
    KEY,
    LEASE,
    PARTITION,
    RATES,
    REPLACEMENT_ENVELOPES,
    REPLACEMENT_INTENDED_RECEIPT,
    RESTAGES_WITHOUT_AN_INTENDED_RECEIPT,
    SAME_OBJECT_VERSIONS,
    STAGED_ENVELOPES,
    START,
    TYPED_VERSIONS,
    VERSION,
    VERSION_ID,
    ClaimOperation,
    acquired_claim,
    exact_forms,
    fenced_by,
    intended_receipt_for,
    stage_intended_receipt_for,
    stage_with_intended_receipt,
)
from .test_dynamo_receipt_store import (
    CLAIMS_NO_LONGER_HELD,
    CLAIMS_WITHOUT_A_TOKEN,
    COMPLETED_AT_TEXT,
    FINAL_STATUSES,
    FULLY_DESCRIBED_VERSION,
    MONTHLY_PARTITION,
    REPLACEMENT_PAYLOAD,
    SEQUENCER,
    STAGED_PAYLOAD,
    STAGING_LIMIT_BYTES,
    TOO_LARGE_ENVELOPES,
    LostClaim,
    RawItem,
    RecordedRequest,
    StoredItem,
    acquired_item,
    create_objects_table,
    envelopes_compressing_to,
    expired_claim_item,
    gzipped_json,
    item_key,
    location_of,
    milliseconds_since_epoch,
    object_key_of_bytes,
    operations_of,
    publishing_item,
    raw_item,
    staged_json,
    stored_bytes,
    stored_items,
    without_attribute,
)

INTENDED_RECEIPT_ATTRIBUTE = "intendedReceipt"
OBJECT_MAP: StoredItem = {
    "bucket": BUCKET,
    "key": KEY.key,
    "size": 1024,
    "etag": "etag-1",
}
FULL_OBJECT_MAP: StoredItem = {
    **OBJECT_MAP,
    "sequencer": SEQUENCER,
    "versionId": VERSION_ID,
    "checksumSha256": CHECKSUM.sha256,
    "checksumType": CHECKSUM.checksum_type.value,
}
FULL_INTENDED_MAP: StoredItem = {
    "status": "committed",
    "object": OBJECT_MAP,
    "table": "example_db.inventory",
    "partition": "2026",
    "partitionKeys": ["year"],
    "partitionTable": "example_db.inventory",
    "fingerprint": FINGERPRINT,
    "recordCountQuality": "exact",
    "recordCount": 100,
}
REPLACEMENT_INTENDED_MAP: StoredItem = {
    **FULL_INTENDED_MAP,
    "status": "ignored",
    "fingerprint": "fingerprint-2",
    "recordCountQuality": "estimated",
    "recordCount": 40,
}
STATUS_ONLY_MAP: StoredItem = {"status": "committed", "object": OBJECT_MAP}
REQUIRED_OBJECT_MEMBERS = ("bucket", "key", "size", "etag")
RELEASED_MEMBERS = ("token", "leaseUntil")
HeldItem = Callable[[ObjectVersion, TableAttributeValueTypeDef], StoredItem]


def intended_map(**members: TableAttributeValueTypeDef) -> StoredItem:
    return {**FULL_INTENDED_MAP, **members}


def lacking(*names: str) -> StoredItem:
    return {
        name: value for name, value in FULL_INTENDED_MAP.items() if name not in names
    }


def object_map(version: ObjectVersion) -> StoredItem:
    attributes: StoredItem = {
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


def with_object(**members: TableAttributeValueTypeDef) -> StoredItem:
    return intended_map(object={**OBJECT_MAP, **members})


def receipt_of(
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    partition: PartitionRef | None = PARTITION,
    fingerprint: str | None = FINGERPRINT,
    record_count: RecordCount | None = EXACT_COUNT,
    table: bool = True,
) -> Receipt:
    return Receipt(
        VERSION,
        status,
        partition,
        fingerprint,
        record_count,
        INVENTORY if table else None,
    )


def expired_publishing_item(
    version: ObjectVersion, intended: TableAttributeValueTypeDef
) -> StoredItem:
    return {
        **publishing_item(gzipped_json([])),
        **item_key(version),
        INTENDED_RECEIPT_ATTRIBUTE: intended,
    }


def released_publishing_item(
    version: ObjectVersion, intended: TableAttributeValueTypeDef
) -> StoredItem:
    item = expired_publishing_item(version, intended)

    return {name: value for name, value in item.items() if name not in RELEASED_MEMBERS}


def stage_no_envelopes_with_intended_receipt(
    receipt_store: ReceiptStore, claim: Claim
) -> None:
    receipt_store.stage(claim, (), intended_receipt=INTENDED_RECEIPT)


def stored_intended_receipt(item: RawItem) -> object:
    return item.get(INTENDED_RECEIPT_ATTRIBUTE)


def without_intended_receipt(item: RawItem) -> RawItem:
    return {
        name: value
        for name, value in item.items()
        if name != INTENDED_RECEIPT_ATTRIBUTE
    }


def claimed_receipt(claim: Claim) -> Receipt:
    assert claim.intended_receipt is not None

    return claim.intended_receipt


INTENDED_SHAPES = [
    pytest.param(INTENDED_RECEIPT, FULL_INTENDED_MAP, id="every-detail"),
    pytest.param(
        REPLACEMENT_INTENDED_RECEIPT,
        REPLACEMENT_INTENDED_MAP,
        id="every-detail-with-an-estimated-count",
    ),
    pytest.param(
        Receipt(VERSION, ReceiptStatus.COMMITTED),
        STATUS_ONLY_MAP,
        id="status-only",
    ),
    pytest.param(
        receipt_of(record_count=RecordCount.exact(0)),
        intended_map(recordCount=0),
        id="exact-count-of-zero",
    ),
    pytest.param(
        receipt_of(record_count=RecordCount.unknown()),
        {**lacking("recordCount"), "recordCountQuality": "unknown"},
        id="unknown-count-has-no-value",
    ),
    pytest.param(
        receipt_of(partition=None, record_count=None, table=False),
        {**STATUS_ONLY_MAP, "fingerprint": FINGERPRINT},
        id="fingerprint-only",
    ),
    pytest.param(
        receipt_of(partition=None, fingerprint=None, table=False),
        {**STATUS_ONLY_MAP, "recordCountQuality": "exact", "recordCount": 100},
        id="count-only",
    ),
    pytest.param(
        receipt_of(partition=None, fingerprint=None, record_count=None),
        {**STATUS_ONLY_MAP, "table": "example_db.inventory"},
        id="table-only",
    ),
    pytest.param(
        receipt_of(fingerprint=None, record_count=None),
        {
            **STATUS_ONLY_MAP,
            "table": "example_db.inventory",
            "partition": "2026",
            "partitionKeys": ["year"],
            "partitionTable": "example_db.inventory",
        },
        id="partition-of-a-table",
    ),
    pytest.param(
        receipt_of(table=False),
        lacking("table"),
        id="partition-without-a-table",
    ),
    pytest.param(
        receipt_of(partition=PartitionRef(RATES, ("year",), ("2026",)), table=False),
        {**lacking("table"), "partitionTable": "example_db.rates"},
        id="partition-of-another-table-without-a-table",
    ),
    pytest.param(
        receipt_of(partition=MONTHLY_PARTITION),
        intended_map(partition="2026/10", partitionKeys=["year", "month"]),
        id="partition-with-two-keys",
    ),
]
STATUS_SHAPES = [
    pytest.param(
        receipt_of(status),
        intended_map(status=status.value),
        id=status.value,
    )
    for status in FINAL_STATUSES
]
TYPED_SHAPES = [
    pytest.param(
        Receipt(FULLY_DESCRIBED_VERSION, ReceiptStatus.COMMITTED),
        {**STATUS_ONLY_MAP, "object": FULL_OBJECT_MAP},
        id="every-version-detail",
    )
]
UNHELD_ITEMS = [
    pytest.param(expired_publishing_item, id="expired-lease"),
    pytest.param(released_publishing_item, id="released"),
]
STAGINGS = [
    pytest.param(stage_with_intended_receipt, id="with-an-intended-receipt"),
    pytest.param(
        stage_no_envelopes_with_intended_receipt,
        id="no-envelopes-with-an-intended-receipt",
    ),
    *RESTAGES_WITHOUT_AN_INTENDED_RECEIPT,
]
CORRUPT_INTENDED_RECEIPTS = [
    pytest.param("committed", id="text"),
    pytest.param(7, id="number"),
    pytest.param([FULL_INTENDED_MAP], id="list"),
    pytest.param({}, id="empty-map"),
    pytest.param(lacking("status"), id="without-a-status"),
    pytest.param(intended_map(status=7), id="status-as-number"),
    pytest.param(intended_map(status="vanished"), id="unknown-status"),
    pytest.param(intended_map(status="processing"), id="status-processing"),
    pytest.param(intended_map(status="publishing"), id="status-publishing"),
    pytest.param(lacking("object"), id="without-an-object"),
    pytest.param(intended_map(object="example-lake"), id="object-as-text"),
    pytest.param(intended_map(object=7), id="object-as-number"),
    pytest.param(intended_map(object=[OBJECT_MAP]), id="object-as-list"),
    pytest.param(intended_map(object={}), id="object-as-empty-map"),
    *[
        pytest.param(
            intended_map(
                object={
                    name: value for name, value in OBJECT_MAP.items() if name != missing
                }
            ),
            id=f"object-without-{missing}",
        )
        for missing in REQUIRED_OBJECT_MEMBERS
    ],
    pytest.param(with_object(size="1024"), id="object-size-as-text"),
    pytest.param(with_object(size=True), id="object-size-as-boolean"),
    pytest.param(with_object(size=Decimal(-1)), id="object-negative-size"),
    pytest.param(with_object(size=Decimal("1.5")), id="object-fractional-size"),
    pytest.param(with_object(etag=" "), id="object-blank-etag"),
    pytest.param(with_object(versionId=" "), id="object-blank-version-id"),
    pytest.param(with_object(sequencer=7), id="object-sequencer-as-number"),
    pytest.param(
        with_object(checksumSha256=CHECKSUM.sha256, checksumType="CRC32"),
        id="object-unknown-checksum-type",
    ),
    pytest.param(
        with_object(checksumSha256=CHECKSUM.sha256),
        id="object-checksum-without-a-type",
    ),
    pytest.param(lacking("partitionTable"), id="partition-without-a-table"),
    pytest.param(lacking("partitionKeys"), id="partition-without-key-names"),
    pytest.param(intended_map(partitionKeys="year"), id="key-names-as-text"),
    pytest.param(
        intended_map(partitionKeys=["year", "month"]),
        id="more-key-names-than-values",
    ),
    pytest.param(
        intended_map(partitionTable="inventory"),
        id="partition-table-without-a-database",
    ),
    pytest.param(intended_map(partitionTable=" "), id="blank-partition-table"),
    pytest.param(intended_map(partitionTable=7), id="partition-table-as-number"),
    pytest.param(
        intended_map(table=RATES.qualified_name),
        id="table-differing-from-the-partition-table",
    ),
    pytest.param(
        intended_map(partitionTable=INVENTORY_IN_OTHER_DATABASE.qualified_name),
        id="partition-table-in-another-database",
    ),
    pytest.param(intended_map(table="inventory"), id="table-without-a-database"),
    pytest.param(lacking("recordCountQuality"), id="record-count-without-a-quality"),
    pytest.param(lacking("recordCount"), id="exact-count-without-a-value"),
    pytest.param(
        intended_map(recordCount=Decimal("1.5")), id="fractional-record-count"
    ),
    pytest.param(
        intended_map(recordCountQuality="guessed"), id="unknown-count-quality"
    ),
    pytest.param(
        intended_map(recordCountQuality="unknown"), id="unknown-count-with-a-value"
    ),
    pytest.param(
        {**lacking("recordCount"), "recordCountQuality": "estimated"},
        id="estimated-count-without-a-value",
    ),
    pytest.param(intended_map(recordCount=Decimal(-1)), id="negative-record-count"),
    pytest.param(intended_map(recordCount="100"), id="record-count-as-text"),
    pytest.param(intended_map(recordCount=True), id="record-count-as-boolean"),
    pytest.param(
        intended_map(recordCountQuality=7), id="record-count-quality-as-number"
    ),
    pytest.param(intended_map(partition=""), id="empty-partition-path"),
    pytest.param(intended_map(partition=7), id="partition-as-number"),
    pytest.param(intended_map(partitionKeys=[]), id="no-key-names"),
    pytest.param(intended_map(partitionKeys=[" "]), id="blank-key-name"),
    pytest.param(intended_map(partitionKeys=[7]), id="key-names-as-numbers"),
    pytest.param(
        intended_map(partition="2026/10", partitionKeys=["year", "year"]),
        id="duplicate-key-names",
    ),
    pytest.param(
        intended_map(partition="2026/", partitionKeys=["year", "month"]),
        id="partition-with-an-empty-value",
    ),
    pytest.param(intended_map(fingerprint=7), id="fingerprint-as-number"),
]
STAMPED_RECEIPT = Receipt(
    VERSION,
    ReceiptStatus.COMMITTED,
    PARTITION,
    FINGERPRINT,
    EXACT_COUNT,
    INVENTORY,
    START,
)
STAGED_INTENDED_MAPS = [
    pytest.param(INTENDED_RECEIPT, FULL_INTENDED_MAP, id="without-a-completion-time"),
    pytest.param(
        STAMPED_RECEIPT,
        {**FULL_INTENDED_MAP, "completedAt": COMPLETED_AT_TEXT},
        id="with-a-completion-time",
    ),
]
SPECIAL_PARTITIONS = [
    pytest.param(
        ("dt/part", "region#"),
        ("2026-01-15", "us east"),
        "2026-01-15/us east",
        id="keys-with-a-slash-and-a-hash",
    ),
    pytest.param(
        ("year",), ("20%26 =a#b",), "20%26 =a#b", id="value-with-reserved-characters"
    ),
    pytest.param(
        ("ünï ✓", "été"),
        ("日本", "東京 #1"),
        "日本/東京 #1",
        id="unicode-keys-and-values",
    ),
    pytest.param(
        ("a,b", "c:d", "e.f"),
        ("1", "2", "3"),
        "1/2/3",
        id="keys-with-other-separators",
    ),
    pytest.param(
        ("year ", " month"),
        ("2026", "  10 "),
        "2026/  10 ",
        id="keys-and-values-with-surrounding-spaces",
    ),
]
SPECIAL_VERSIONS = [
    pytest.param(
        ObjectVersion(
            ObjectKey(BUCKET, "lake/inventory/dt=2026-01-15/ünï #1 %20 + part.parquet"),
            1024,
            "etag-1",
        ),
        id="special-characters-in-the-key",
    ),
    pytest.param(
        ObjectVersion(object_key_of_bytes(1024), 1024, "etag-1"),
        id="longest-multibyte-key",
    ),
]
HEAVIEST_VERSION = ObjectVersion(
    object_key_of_bytes(1024),
    1024,
    "etag-1",
    SEQUENCER,
    version_id=VERSION_ID,
    checksum=CHECKSUM,
)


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


class TestDynamoIntendedReceiptStaging:
    @pytest.mark.parametrize(
        ("receipt", "expected"), [*INTENDED_SHAPES, *STATUS_SHAPES, *TYPED_SHAPES]
    )
    def test_staging_stores_the_intended_receipt_as_a_map(
        self,
        table: Table,
        store: DynamoReceiptStore,
        receipt: Receipt,
        expected: StoredItem,
    ) -> None:
        claim = acquired_claim(store, receipt.version)

        store.stage(claim, STAGED_ENVELOPES, intended_receipt=receipt)

        assert stored_intended_receipt(raw_item(table, receipt.version)) == expected

    def test_staging_an_intended_receipt_publishes_the_envelopes_in_the_same_item(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        stage_with_intended_receipt(store, acquired_claim(store))

        item = raw_item(table)

        assert item["status"] == "publishing"
        assert json.loads(staged_json(item)) == STAGED_PAYLOAD
        assert stored_intended_receipt(item) == FULL_INTENDED_MAP

    def test_staging_no_envelopes_with_an_intended_receipt_keeps_the_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        stage_no_envelopes_with_intended_receipt(store, acquired_claim(store))

        item = raw_item(table)

        assert staged_json(item) == "[]"
        assert stored_intended_receipt(item) == FULL_INTENDED_MAP

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_an_intended_receipt_observed_with_other_metadata_stores_the_observed_metadata(
        self,
        table: Table,
        store: DynamoReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        store.stage(
            acquired_claim(store, held),
            STAGED_ENVELOPES,
            intended_receipt=intended_receipt_for(observed),
        )

        assert stored_intended_receipt(raw_item(table, held)) == {
            **FULL_INTENDED_MAP,
            "object": object_map(observed),
        }

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_an_intended_receipt_of_a_typed_version_stores_every_version_detail(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        store.stage(
            acquired_claim(store, version),
            STAGED_ENVELOPES,
            intended_receipt=intended_receipt_for(version),
        )

        assert stored_intended_receipt(raw_item(table, version)) == {
            **FULL_INTENDED_MAP,
            "object": object_map(version),
        }

    def test_staging_without_an_intended_receipt_stores_none(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), STAGED_ENVELOPES)

        assert INTENDED_RECEIPT_ATTRIBUTE not in raw_item(table)

    @pytest.mark.parametrize(("receipt", "stored"), STAGED_INTENDED_MAPS)
    def test_staging_an_intended_receipt_adds_the_map_and_changes_nothing_else(
        self,
        table: Table,
        store: DynamoReceiptStore,
        receipt: Receipt,
        stored: StoredItem,
    ) -> None:
        claim = acquired_claim(store)
        store.stage(claim, STAGED_ENVELOPES)
        before = raw_item(table)

        store.stage(claim, STAGED_ENVELOPES, intended_receipt=receipt)

        item = raw_item(table)
        assert stored_intended_receipt(item) == stored
        assert without_intended_receipt(item) == before

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_staged_intended_receipt_is_not_a_final_receipt(
        self, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        store.stage(
            acquired_claim(store), STAGED_ENVELOPES, intended_receipt=receipt_of(status)
        )

        assert list(store.receipts_for_table(INVENTORY, status)) == []
        assert store.receipts_for_object(KEY) == ObjectReceipts(in_flight=(VERSION,))

    def test_envelopes_compressing_to_exactly_the_limit_are_staged_with_the_heaviest_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(
            acquired_claim(store, HEAVIEST_VERSION),
            envelopes_compressing_to(STAGING_LIMIT_BYTES),
            intended_receipt=intended_receipt_for(HEAVIEST_VERSION),
        )

        item = raw_item(table, HEAVIEST_VERSION)
        assert len(stored_bytes(item["pendingEnvelopes"])) == STAGING_LIMIT_BYTES
        assert stored_intended_receipt(item) == {
            **FULL_INTENDED_MAP,
            "object": object_map(HEAVIEST_VERSION),
        }

    def test_envelopes_compressing_one_byte_beyond_the_limit_are_refused_with_an_intended_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        before = raw_item(table)

        with pytest.raises(StagedEnvelopesTooLarge):
            store.stage(
                claim,
                envelopes_compressing_to(STAGING_LIMIT_BYTES + 1),
                intended_receipt=INTENDED_RECEIPT,
            )

        assert raw_item(table) == before


class TestDynamoIntendedReceiptRestaging:
    def test_staging_again_replaces_the_intended_receipt_and_the_envelopes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        stage_with_intended_receipt(store, claim)

        store.stage(
            claim,
            REPLACEMENT_ENVELOPES,
            intended_receipt=REPLACEMENT_INTENDED_RECEIPT,
        )

        item = raw_item(table)
        assert stored_intended_receipt(item) == REPLACEMENT_INTENDED_MAP
        assert json.loads(staged_json(item)) == REPLACEMENT_PAYLOAD

    def test_staging_a_smaller_intended_receipt_leaves_no_member_of_the_earlier_one(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        stage_with_intended_receipt(store, claim)

        store.stage(
            claim,
            STAGED_ENVELOPES,
            intended_receipt=Receipt(VERSION, ReceiptStatus.COMMITTED),
        )

        assert stored_intended_receipt(raw_item(table)) == STATUS_ONLY_MAP

    @pytest.mark.parametrize("restage", RESTAGES_WITHOUT_AN_INTENDED_RECEIPT)
    def test_staging_again_without_an_intended_receipt_removes_it_and_replaces_the_envelopes(
        self, table: Table, store: DynamoReceiptStore, restage: ClaimOperation
    ) -> None:
        claim = acquired_claim(store)
        stage_with_intended_receipt(store, claim)

        restage(store, claim)

        item = raw_item(table)
        assert INTENDED_RECEIPT_ATTRIBUTE not in item
        assert item["status"] == "publishing"
        assert json.loads(staged_json(item)) == REPLACEMENT_PAYLOAD

    def test_staging_again_with_an_intended_receipt_adds_it_to_envelopes_staged_without_one(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        store.stage(claim, STAGED_ENVELOPES)

        store.stage(claim, REPLACEMENT_ENVELOPES, intended_receipt=INTENDED_RECEIPT)

        assert stored_intended_receipt(raw_item(table)) == FULL_INTENDED_MAP

    def test_an_oversized_restage_keeps_the_staged_intended_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        stage_with_intended_receipt(store, claim)
        before = raw_item(table)

        with pytest.raises(StagedEnvelopesTooLarge):
            store.stage(
                claim,
                TOO_LARGE_ENVELOPES,
                intended_receipt=REPLACEMENT_INTENDED_RECEIPT,
            )

        assert raw_item(table) == before


class TestDynamoIntendedReceiptLifecycle:
    @pytest.mark.parametrize(
        ("receipt", "stored"), [*INTENDED_SHAPES, *STATUS_SHAPES, *TYPED_SHAPES]
    )
    def test_a_released_intended_receipt_comes_back_with_every_later_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        receipt: Receipt,
        stored: StoredItem,
    ) -> None:
        claim = acquired_claim(store, receipt.version)
        store.stage(claim, STAGED_ENVELOPES, intended_receipt=receipt)
        store.release(claim)

        first = store.claim(receipt.version, LEASE)
        store.release(first)
        second = store.claim(receipt.version, LEASE)

        assert claimed_receipt(first) == receipt
        assert claimed_receipt(second) == receipt
        assert exact_forms([claimed_receipt(second).version]) == exact_forms(
            [receipt.version]
        )
        assert stored_intended_receipt(raw_item(table, receipt.version)) == stored

    @pytest.mark.parametrize(("keys", "values", "path"), SPECIAL_PARTITIONS)
    def test_a_partition_with_special_characters_is_stored_and_claimed_unchanged(
        self,
        table: Table,
        store: DynamoReceiptStore,
        keys: tuple[str, ...],
        values: tuple[str, ...],
        path: str,
    ) -> None:
        partition = PartitionRef(INVENTORY, keys, values)
        claim = acquired_claim(store)
        store.stage(
            claim, STAGED_ENVELOPES, intended_receipt=receipt_of(partition=partition)
        )
        store.release(claim)

        reclaimed = store.claim(VERSION, LEASE)

        assert stored_intended_receipt(raw_item(table)) == {
            **FULL_INTENDED_MAP,
            "partition": path,
            "partitionKeys": list(keys),
        }
        assert claimed_receipt(reclaimed).partition == partition

    @pytest.mark.parametrize("version", SPECIAL_VERSIONS)
    def test_an_object_key_with_special_characters_is_stored_and_claimed_unchanged(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        claim = acquired_claim(store, version)
        store.stage(
            claim, STAGED_ENVELOPES, intended_receipt=intended_receipt_for(version)
        )
        store.release(claim)

        reclaimed = store.claim(version, LEASE)

        assert stored_intended_receipt(raw_item(table, version)) == {
            **FULL_INTENDED_MAP,
            "object": object_map(version),
        }
        assert exact_forms([claimed_receipt(reclaimed).version]) == exact_forms(
            [version]
        )

    def test_releasing_keeps_the_intended_receipt_and_the_staged_envelopes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        stage_with_intended_receipt(store, claim)
        staged = staged_json(raw_item(table))

        store.release(claim)

        item = raw_item(table)
        assert stored_intended_receipt(item) == FULL_INTENDED_MAP
        assert staged_json(item) == staged
        assert item["status"] == "publishing"
        assert "token" not in item
        assert "leaseUntil" not in item

    @pytest.mark.parametrize("receipt", FINAL_RECEIPTS)
    def test_completing_removes_the_intended_receipt(
        self, table: Table, store: DynamoReceiptStore, receipt: Receipt
    ) -> None:
        claim = acquired_claim(store)
        stage_with_intended_receipt(store, claim)

        store.complete(claim, receipt)

        item = raw_item(table)
        assert item["status"] == receipt.status.value
        assert INTENDED_RECEIPT_ATTRIBUTE not in item

    def test_reopening_a_quarantined_item_removes_the_intended_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=expired_claim_item(
                status="quarantined",
                leaseUntil=milliseconds_since_epoch(START + LEASE),
                pendingEnvelopes=gzipped_json([]),
                intendedReceipt=FULL_INTENDED_MAP,
            )
        )

        assert store.reopen(VERSION) is True

        assert stored_items(table) == [acquired_item(status="processing")]


class TestDynamoIntendedReceiptClaims:
    @pytest.mark.parametrize("held_item", UNHELD_ITEMS)
    @pytest.mark.parametrize(("expected", "stored"), INTENDED_SHAPES)
    def test_a_claim_decodes_the_stored_intended_receipt(
        self,
        table: Table,
        store: DynamoReceiptStore,
        held_item: HeldItem,
        expected: Receipt,
        stored: StoredItem,
    ) -> None:
        table.put_item(Item=held_item(VERSION, stored))

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.intended_receipt == expected
        assert exact_forms([claimed_receipt(claim).version]) == exact_forms(
            [expected.version]
        )

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_claim_decodes_the_observed_metadata_of_the_same_generation(
        self,
        table: Table,
        store: DynamoReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        stored = {**STATUS_ONLY_MAP, "object": object_map(observed)}
        table.put_item(Item=expired_publishing_item(held, stored))

        claim = store.claim(held, LEASE)

        assert exact_forms([claimed_receipt(claim).version]) == exact_forms([observed])

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_claim_decodes_every_version_detail_of_a_typed_version(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        stored = {**STATUS_ONLY_MAP, "object": object_map(version)}
        table.put_item(Item=expired_publishing_item(version, stored))

        claim = store.claim(version, LEASE)

        assert exact_forms([claimed_receipt(claim).version]) == exact_forms([version])

    def test_a_claim_of_an_item_without_an_intended_receipt_carries_none(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=without_attribute(
                expired_publishing_item(VERSION, FULL_INTENDED_MAP),
                INTENDED_RECEIPT_ATTRIBUTE,
            )
        )

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.intended_receipt is None

    def test_a_busy_claim_carries_no_intended_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item={
                **expired_publishing_item(VERSION, FULL_INTENDED_MAP),
                "leaseUntil": milliseconds_since_epoch(START + LEASE),
            }
        )

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY
        assert claim.intended_receipt is None

    def test_a_finalized_claim_carries_no_intended_receipt(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item={
                **expired_publishing_item(VERSION, FULL_INTENDED_MAP),
                "status": "committed",
                "updatedAt": COMPLETED_AT_TEXT,
            }
        )

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED
        assert claim.intended_receipt is None


class TestDynamoIntendedReceiptCorruption:
    @pytest.mark.parametrize("stored", CORRUPT_INTENDED_RECEIPTS)
    def test_a_corrupt_intended_receipt_is_reported_with_its_keys(
        self,
        table: Table,
        store: DynamoReceiptStore,
        stored: TableAttributeValueTypeDef,
    ) -> None:
        item = expired_publishing_item(VERSION, stored)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.claim(VERSION, LEASE)

        assert location_of(item) in str(raised.value)

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_stored_intended_receipt_of_another_generation_is_a_state_error(
        self, table: Table, store: DynamoReceiptStore, other: ObjectVersion
    ) -> None:
        stored = {**STATUS_ONLY_MAP, "object": object_map(other)}
        table.put_item(Item=expired_publishing_item(VERSION, stored))

        with pytest.raises(StateError):
            store.claim(VERSION, LEASE)


class TestDynamoIntendedReceiptRequests:
    @pytest.mark.parametrize("staging", STAGINGS)
    def test_every_staging_is_one_conditional_write(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        staging: ClaimOperation,
    ) -> None:
        claim = acquired_claim(store)
        recorded_requests.clear()

        staging(store, claim)

        assert operations_of(recorded_requests) == ["UpdateItem"]
        assert "ConditionExpression" in recorded_requests[0].parameters

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_an_intended_receipt_of_another_generation_is_fenced_without_any_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        other: ObjectVersion,
    ) -> None:
        claim = acquired_claim(store)
        recorded_requests.clear()

        fenced = fenced_by(stage_intended_receipt_for(other), store, claim)

        assert fenced.version == VERSION
        assert recorded_requests == []

    @pytest.mark.parametrize("claim", CLAIMS_WITHOUT_A_TOKEN)
    def test_an_intended_receipt_staged_on_a_claim_without_a_token_is_fenced_without_any_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        claim: Claim,
    ) -> None:
        fenced = fenced_by(stage_with_intended_receipt, store, claim)

        assert fenced.version == VERSION
        assert recorded_requests == []

    @pytest.mark.parametrize("lose_claim", CLAIMS_NO_LONGER_HELD)
    def test_a_fenced_staging_of_an_intended_receipt_is_one_write_and_leaves_the_items_untouched(
        self,
        table: Table,
        store: DynamoReceiptStore,
        clock: ManualClock,
        recorded_requests: list[RecordedRequest],
        lose_claim: LostClaim,
    ) -> None:
        claim = lose_claim(store, clock)
        before = stored_items(table)
        recorded_requests.clear()

        fenced_by(stage_with_intended_receipt, store, claim)

        assert operations_of(recorded_requests) == ["UpdateItem"]
        assert stored_items(table) == before
