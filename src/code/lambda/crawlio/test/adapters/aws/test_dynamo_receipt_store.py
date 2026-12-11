import gzip
import hashlib
import json
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache, partial
from itertools import islice

import boto3
import pytest
from boto3.dynamodb.types import Binary, TypeSerializer
from botocore.exceptions import ClientError
from botocore.model import OperationModel
from botocore.stub import Stubber
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import Envelope, EventError, LayoutViolation
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    PartitionRef,
)
from crawlio.domain.state import Claim, ClaimStatus, Receipt, ReceiptStatus, StateError
from crawlio.ports.receipt_store import ReceiptStore, StagedEnvelopesTooLarge
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource, Table
from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef

from ...contracts.receipt_store_contract import (
    BUCKET,
    CHECKSUM,
    CHECKSUMMED_VERSION,
    CLAIM_OPERATIONS,
    FINGERPRINT,
    FORGED_TOKEN,
    INDEPENDENT_VERSIONS,
    INVENTORY,
    KEY,
    LEASE,
    NON_POSITIVE_LIMITS,
    NULL_VERSION,
    ONE_MONTH,
    ONE_SECOND,
    OTHER_KEY_VERSION,
    PARTITION,
    RATES,
    RECEIPTS_WITHOUT_A_TABLE,
    REPLACEMENT_ENVELOPES,
    RESEQUENCED_VERSION,
    REWRITTEN_VERSION,
    SEQUENCED_VERSION,
    STAGED_ENVELOPES,
    START,
    STATUSES_OTHER_THAN_QUARANTINED,
    VERSION,
    VERSION_ID,
    VERSIONED_CHECKSUMMED_VERSION,
    VERSIONED_VERSION,
    ClaimOperation,
    ReceiptStoreContract,
    acquired_claim,
    complete_as_committed,
    complete_for_table,
    complete_with_receipt_for,
    fenced_by,
    finalized_claim,
    listed_receipts,
    listed_versions,
    quarantine,
    take_over,
    token_of,
    version_numbered,
    wrapped,
)

RawItem = Mapping[str, object]
StoredItem = dict[str, TableAttributeValueTypeDef]

TABLE_NAME = "crawlio-objects"
RECEIPT_INDEX = "gsi1"
INDEX_ATTRIBUTES = ("gsi1pk", "gsi1sk")
EXPIRY_ATTRIBUTE = "expiresAt"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_MILLISECOND = timedelta(milliseconds=1)
QUARTER_SECOND = timedelta(milliseconds=250)
DEFAULT_TTL = timedelta(days=45)
CUSTOM_TTL = timedelta(days=7)
TOKEN_PATTERN = re.compile(r"[0-9a-f]{32}")
UNSET_GZIP_TIMESTAMP = bytes(4)
SERIALIZER = TypeSerializer()
CONDITION_FAILED = "ConditionalCheckFailedException"
THROTTLING = "ThrottlingException"
SEQUENCER = "0055AED6DCD90281E5"
OBJECT_METADATA = (
    "bucket",
    "key",
    "size",
    "etag",
    "sequencer",
    "versionId",
    "checksumSha256",
    "checksumType",
)
VERSION_ATTRIBUTES = frozenset({"versionId", "checksumSha256", "checksumType"})
COMPOSITE_CHECKSUM = ObjectChecksum(f"{CHECKSUM.sha256}-3", ChecksumType.COMPOSITE)
COMPOSITE_VERSION = ObjectVersion(KEY, 1024, "etag-1", checksum=COMPOSITE_CHECKSUM)
VERSIONED_COMPOSITE_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", version_id=VERSION_ID, checksum=COMPOSITE_CHECKSUM
)
FULLY_DESCRIBED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", SEQUENCER, version_id=VERSION_ID, checksum=CHECKSUM
)
ZERO_BYTE_VERSION = ObjectVersion(KEY, 0, "etag-empty")
DIFFERENT_SIZE_VERSION = ObjectVersion(KEY, 4096, "etag-1")
OTHER_BUCKET_VERSION = ObjectVersion(ObjectKey("other-lake", KEY.key), 1024, "etag-1")
MONTHLY_PARTITION = PartitionRef(INVENTORY, ("year", "month"), ("2026", "10"))
HELD_CLAIM = Claim.acquired(VERSION, FORGED_TOKEN)
FINAL_STATUSES = [status for status in ReceiptStatus if status.is_final]
LIVE_STATUSES = [ReceiptStatus.PROCESSING, ReceiptStatus.PUBLISHING]
COMPLETED_AT_TEXT = "2026-01-15T12:00:00.000000Z"
OTHER_HOLDER_TOKEN = "0" * 32
RATES_COMMITTED_PARTITION = "TABLE#example_db.rates#committed"


def index_sort_key(completed_at_text: str, key: ObjectKey) -> str:
    return f"{completed_at_text}#{hashlib.sha256(key.key.encode()).hexdigest()}"


COMMITTED_INDEX = {
    "gsi1pk": "TABLE#example_db.inventory#committed",
    "gsi1sk": index_sort_key(COMPLETED_AT_TEXT, KEY),
}
QUARANTINED_INDEX = {
    "gsi1pk": "TABLE#example_db.inventory#quarantined",
    "gsi1sk": index_sort_key(COMPLETED_AT_TEXT, KEY),
}
REOPENED_INDEX = {
    "gsi1pk": "TABLE#example_db.inventory#reopened",
    "gsi1sk": QUARANTINED_INDEX["gsi1sk"],
}
STAGING_LIMIT_BYTES = 350 * 1024
INDEX_KEY_LIMIT_BYTES = 1024
ITEM_LIMIT_BYTES = 400 * 1024
NOISE_ENVELOPE_COUNT = 8
DIGESTS_PER_NOISE_ENVELOPE = 1280
COMPLETION_DELAY = timedelta(minutes=1, microseconds=123456)
COMPLETION_DELAY_TEXT = "2026-01-15T12:01:00.123456Z"
COMPLETION_TIMES = [
    pytest.param(timedelta(0), COMPLETED_AT_TEXT, id="whole-second"),
    pytest.param(
        timedelta(microseconds=7),
        "2026-01-15T12:00:00.000007Z",
        id="padded-microseconds",
    ),
    pytest.param(
        COMPLETION_DELAY, COMPLETION_DELAY_TEXT, id="minutes-and-microseconds"
    ),
]
STAGED_PAYLOAD: object = json.loads(
    json.dumps([envelope.to_dict() for envelope in STAGED_ENVELOPES])
)
REPLACEMENT_PAYLOAD: object = json.loads(
    json.dumps([envelope.to_dict() for envelope in REPLACEMENT_ENVELOPES])
)
RECEIPT_DETAILS = [
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.exact(100),
            INVENTORY,
        ),
        {
            "status": "committed",
            "table": "example_db.inventory",
            "partition": "2026",
            "fingerprint": FINGERPRINT,
            "recordCount": 100,
            "recordCountQuality": "exact",
            **COMMITTED_INDEX,
        },
        id="exact-count",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.estimated(100),
            INVENTORY,
        ),
        {
            "status": "committed",
            "table": "example_db.inventory",
            "partition": "2026",
            "fingerprint": FINGERPRINT,
            "recordCount": 100,
            "recordCountQuality": "estimated",
            **COMMITTED_INDEX,
        },
        id="estimated-count",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.exact(0),
            INVENTORY,
        ),
        {
            "status": "committed",
            "table": "example_db.inventory",
            "partition": "2026",
            "fingerprint": FINGERPRINT,
            "recordCount": 0,
            "recordCountQuality": "exact",
            **COMMITTED_INDEX,
        },
        id="exact-count-of-zero",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.unknown(),
            INVENTORY,
        ),
        {
            "status": "committed",
            "table": "example_db.inventory",
            "partition": "2026",
            "fingerprint": FINGERPRINT,
            "recordCountQuality": "unknown",
            **COMMITTED_INDEX,
        },
        id="unknown-count-has-no-value",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            MONTHLY_PARTITION,
            FINGERPRINT,
            RecordCount.exact(7),
            INVENTORY,
        ),
        {
            "status": "committed",
            "table": "example_db.inventory",
            "partition": "2026/10",
            "fingerprint": FINGERPRINT,
            "recordCount": 7,
            "recordCountQuality": "exact",
            **COMMITTED_INDEX,
        },
        id="partition-values-joined-with-slashes",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.QUARANTINED,
            PARTITION,
            FINGERPRINT,
            table=INVENTORY,
        ),
        {
            "status": "quarantined",
            "table": "example_db.inventory",
            "partition": "2026",
            "fingerprint": FINGERPRINT,
            **QUARANTINED_INDEX,
        },
        id="quarantined-without-a-count",
    ),
    pytest.param(
        Receipt(VERSION, ReceiptStatus.COMMITTED, fingerprint=FINGERPRINT),
        {"status": "committed", "fingerprint": FINGERPRINT},
        id="fingerprint-only",
    ),
    pytest.param(
        Receipt(VERSION, ReceiptStatus.COMMITTED, partition=PARTITION, table=INVENTORY),
        {
            "status": "committed",
            "table": "example_db.inventory",
            "partition": "2026",
            **COMMITTED_INDEX,
        },
        id="partition-of-a-table",
    ),
    pytest.param(
        Receipt(VERSION, ReceiptStatus.COMMITTED, record_count=RecordCount.exact(5)),
        {"status": "committed", "recordCount": 5, "recordCountQuality": "exact"},
        id="count-only",
    ),
    pytest.param(
        Receipt(VERSION, ReceiptStatus.COMMITTED, table=INVENTORY),
        {"status": "committed", "table": "example_db.inventory", **COMMITTED_INDEX},
        id="table-only",
    ),
]


def create_objects_table(resource: DynamoDBServiceResource) -> Table:
    table = resource.create_table(
        TableName=TABLE_NAME,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "gsi1pk", "AttributeType": "S"},
            {"AttributeName": "gsi1sk", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": RECEIPT_INDEX,
                "KeySchema": [
                    {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                    {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.update_time_to_live(
        TableName=TABLE_NAME,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": EXPIRY_ATTRIBUTE},
    )

    return table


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


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    operation: str
    parameters: Mapping[str, object]


@pytest.fixture
def recorded_requests(table: Table) -> list[RecordedRequest]:
    requests: list[RecordedRequest] = []

    def record(
        params: Mapping[str, object], model: OperationModel, **_: object
    ) -> None:
        requests.append(RecordedRequest(model.name, dict(params)))

    table.meta.client.meta.events.register("provide-client-params.dynamodb", record)

    return requests


def has_oversized_index_sort_key(params: Mapping[str, object]) -> bool:
    values = params.get("ExpressionAttributeValues")
    if not isinstance(values, Mapping):
        return False
    sort_key = values.get(":gsi1sk")

    return isinstance(sort_key, str) and len(sort_key.encode()) > INDEX_KEY_LIMIT_BYTES


@pytest.fixture
def rejecting_oversized_index_keys(table: Table) -> None:
    def reject(params: Mapping[str, object], **_: object) -> None:
        if has_oversized_index_sort_key(params):
            raise ClientError(
                {
                    "Error": {
                        "Code": "ValidationException",
                        "Message": "Aggregated size of all range keys has exceeded "
                        f"the size limit of {INDEX_KEY_LIMIT_BYTES} bytes",
                    }
                },
                "UpdateItem",
            )

    table.meta.client.meta.events.register(
        "provide-client-params.dynamodb.UpdateItem", reject
    )


def object_partition_key(key: ObjectKey) -> str:
    return "OBJ#" + hashlib.sha256(f"{key.bucket}/{key.key}".encode()).hexdigest()


def milliseconds_since_epoch(moment: datetime) -> int:
    return (moment - EPOCH) // ONE_MILLISECOND


def seconds_since_epoch(moment: datetime) -> int:
    return (moment - EPOCH) // ONE_SECOND


def item_key(version: ObjectVersion) -> dict[str, str]:
    return {"pk": object_partition_key(version.key), "sk": version.generation}


def raw_item(table: Table, version: ObjectVersion = VERSION) -> RawItem:
    return table.get_item(Key=item_key(version), ConsistentRead=True)["Item"]


def stored_item_count(table: Table) -> int:
    return table.scan()["Count"]


def stored_bytes(value: object) -> bytes:
    assert isinstance(value, Binary)

    return SERIALIZER.serialize(value)["B"]


def staged_json(item: RawItem) -> str:
    return gzip.decompress(stored_bytes(item["pendingEnvelopes"])).decode()


def acquired_item(**attributes: object) -> RawItem:
    return {
        "pk": object_partition_key(KEY),
        "sk": VERSION.generation,
        "bucket": BUCKET,
        "key": KEY.key,
        "size": VERSION.size,
        "etag": VERSION.etag,
        "claimedObject": claimed_object_of(VERSION),
        **attributes,
    }


def completed_item(**attributes: object) -> RawItem:
    return acquired_item(
        **attributes, **{EXPIRY_ATTRIBUTE: seconds_since_epoch(START + DEFAULT_TTL)}
    )


def partition_attributes_of(receipt: Receipt) -> dict[str, object]:
    if receipt.partition is None:
        return {}

    return {
        "partitionKeys": list(receipt.partition.keys),
        "partitionTable": receipt.partition.table.qualified_name,
    }


def wire(item: RawItem) -> dict[str, object]:
    return {name: SERIALIZER.serialize(value) for name, value in item.items()}


def refuse_next_write(stubber: Stubber, stored: RawItem | None = None) -> None:
    if stored is None:
        stubber.add_client_error("update_item", CONDITION_FAILED)
        return
    stubber.add_client_error(
        "update_item", CONDITION_FAILED, modeled_fields={"Item": wire(stored)}
    )


def re_read_status(stubber: Stubber, status: ReceiptStatus) -> None:
    stubber.add_response("get_item", {"Item": wire({"status": status.value})})


def throttle_every(table: Table, operation: str) -> None:
    def throttle(**_: object) -> None:
        raise ClientError(
            {"Error": {"Code": THROTTLING, "Message": "Rate exceeded"}}, operation
        )

    table.meta.client.meta.events.register(
        f"provide-client-params.dynamodb.{operation}", throttle
    )


def reads_before_writing(operation: ClaimOperation) -> bool:
    return operation is complete_as_committed


def requests_of_a_write(operation: ClaimOperation) -> list[str]:
    if reads_before_writing(operation):
        return ["GetItem", "UpdateItem"]

    return ["UpdateItem"]


def stored_metadata(item: RawItem) -> dict[str, object]:
    return {name: item.get(name) for name in OBJECT_METADATA}


def stored_sort_keys(table: Table) -> list[str]:
    return [str(item["sk"]) for item in table.scan()["Items"]]


def stored_checksum(item: RawItem) -> dict[str, object]:
    return {name: item.get(name) for name in ("checksumSha256", "checksumType")}


def checksum_attributes_of(version: ObjectVersion) -> dict[str, object]:
    if version.checksum is None:
        return {"checksumSha256": None, "checksumType": None}

    return {
        "checksumSha256": version.checksum.sha256,
        "checksumType": version.checksum.checksum_type.value,
    }


def metadata_of(version: ObjectVersion) -> dict[str, object]:
    return {
        "bucket": version.key.bucket,
        "key": version.key.key,
        "size": version.size,
        "etag": version.etag,
        "sequencer": version.sequencer,
        "versionId": version.version_id,
        **checksum_attributes_of(version),
    }


def claimed_object_of(version: ObjectVersion) -> dict[str, object]:
    return {
        name: value for name, value in metadata_of(version).items() if value is not None
    }


def expired_claim_item(**attributes: TableAttributeValueTypeDef) -> StoredItem:
    return {
        **item_key(VERSION),
        "bucket": BUCKET,
        "key": KEY.key,
        "size": VERSION.size,
        "etag": VERSION.etag,
        "claimedObject": claimed_object_of(VERSION),
        "status": "processing",
        "token": FORGED_TOKEN,
        "leaseUntil": milliseconds_since_epoch(START - LEASE),
        EXPIRY_ATTRIBUTE: seconds_since_epoch(START + DEFAULT_TTL),
        **attributes,
    }


def publishing_item(pending: TableAttributeValueTypeDef) -> StoredItem:
    return {
        "pk": object_partition_key(KEY),
        "sk": VERSION.generation,
        "bucket": BUCKET,
        "key": KEY.key,
        "size": VERSION.size,
        "etag": VERSION.etag,
        "claimedObject": claimed_object_of(VERSION),
        "status": "publishing",
        "token": FORGED_TOKEN,
        "leaseUntil": milliseconds_since_epoch(START - LEASE),
        EXPIRY_ATTRIBUTE: seconds_since_epoch(START + DEFAULT_TTL),
        "pendingEnvelopes": pending,
    }


def gzipped(text: str) -> bytes:
    return gzip.compress(text.encode())


def gzipped_json(payload: object) -> bytes:
    return gzipped(json.dumps(payload))


def sha256_chain(length: int) -> Iterator[str]:
    digest = hashlib.sha256(b"crawlio").hexdigest()
    for _ in range(length):
        digest = hashlib.sha256(digest.encode()).hexdigest()
        yield digest


def noise_envelope(number: int, noise: str) -> Envelope:
    key = ObjectKey(BUCKET, f"lake/inventory/noise-{number}.tmp")

    return wrapped(LayoutViolation(INVENTORY, key, noise, START))


def noise_envelopes(count: int, digests_each: int) -> tuple[Envelope, ...]:
    chain = sha256_chain(count * digests_each)

    return tuple(
        noise_envelope(number, "".join(islice(chain, digests_each)))
        for number in range(count)
    )


def staged_payload_size(envelopes: tuple[Envelope, ...]) -> int:
    payload = json.dumps(
        [envelope.to_dict() for envelope in envelopes], separators=(",", ":")
    )

    return len(gzip.compress(payload.encode()))


def index_attributes(item: RawItem) -> dict[str, object]:
    return {name: item[name] for name in INDEX_ATTRIBUTES if name in item}


def listed_item(
    number: int = 0, /, **attributes: TableAttributeValueTypeDef
) -> StoredItem:
    version = version_numbered(number)

    return {
        **item_key(version),
        "bucket": version.key.bucket,
        "key": version.key.key,
        "size": version.size,
        "etag": version.etag,
        "status": "committed",
        "updatedAt": COMPLETED_AT_TEXT,
        "gsi1pk": COMMITTED_INDEX["gsi1pk"],
        "gsi1sk": index_sort_key(COMPLETED_AT_TEXT, version.key),
        **attributes,
    }


def partitioned_listed_item(**attributes: TableAttributeValueTypeDef) -> StoredItem:
    return listed_item(partitionTable=INVENTORY.qualified_name, **attributes)


def without_attribute(item: StoredItem, name: str) -> StoredItem:
    return {attribute: value for attribute, value in item.items() if attribute != name}


def location_of(item: RawItem) -> str:
    return f"pk={item['pk']} sk={item['sk']}"


def listed_keys(receipts: Iterable[Receipt]) -> list[str]:
    return [receipt.version.key.key for receipt in receipts]


def object_key_of_bytes(size: int) -> ObjectKey:
    prefix = "lake/inventory/"
    two_byte_count, one_byte_count = divmod(size - len(prefix), 2)

    return ObjectKey(BUCKET, f"{prefix}{'é' * two_byte_count}{'x' * one_byte_count}")


def query_page(
    items: Sequence[RawItem], continuation: RawItem | None = None
) -> dict[str, object]:
    page: dict[str, object] = {
        "Items": [wire(item) for item in items],
        "Count": len(items),
        "ScannedCount": len(items),
    }
    if continuation is not None:
        page["LastEvaluatedKey"] = wire(
            {"pk": continuation["pk"], "sk": continuation["sk"]}
        )

    return page


def listing_request(
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    limit: int | None = None,
    after: RawItem | None = None,
) -> dict[str, object]:
    request: dict[str, object] = {
        "TableName": TABLE_NAME,
        "IndexName": RECEIPT_INDEX,
        "KeyConditionExpression": "#n0 = :v0",
        "ExpressionAttributeNames": {"#n0": "gsi1pk"},
        "ExpressionAttributeValues": {
            ":v0": f"TABLE#example_db.inventory#{status.value}"
        },
        "ScanIndexForward": False,
    }
    if limit is not None:
        request["Limit"] = limit
    if after is not None:
        request["ExclusiveStartKey"] = {"pk": after["pk"], "sk": after["sk"]}

    return request


def staged_noise_of(length: int) -> tuple[Envelope, ...]:
    return (noise_envelope(0, BOUNDARY_NOISE[:length]),)


@cache
def envelopes_compressing_to(size: int) -> tuple[Envelope, ...]:
    lengths = range(int(size * 1.6), int(size * 1.9))
    smallest = lengths[
        bisect_left(
            lengths,
            size,
            key=lambda length: staged_payload_size(staged_noise_of(length)),
        )
    ]
    envelopes = staged_noise_of(smallest)
    assert staged_payload_size(envelopes) == size

    return envelopes


def hold(store: DynamoReceiptStore) -> None:
    acquired_claim(store)


def stage_while_held(store: DynamoReceiptStore) -> None:
    store.stage(acquired_claim(store), STAGED_ENVELOPES)


def quarantine_with_every_detail(
    store: DynamoReceiptStore, version: ObjectVersion = VERSION
) -> None:
    claim = acquired_claim(store, version)
    store.stage(claim, STAGED_ENVELOPES)
    receipt = Receipt(
        version,
        ReceiptStatus.QUARANTINED,
        PARTITION,
        FINGERPRINT,
        RecordCount.exact(100),
        INVENTORY,
    )

    store.complete(claim, receipt)


def operations_of(recorded_requests: list[RecordedRequest]) -> list[str]:
    return [request.operation for request in recorded_requests]


def stored_items(table: Table) -> Sequence[RawItem]:
    return table.scan()["Items"]


BOUNDARY_NOISE = "".join(islice(sha256_chain(12000), 12000))


TOO_LARGE_ENVELOPES = noise_envelopes(NOISE_ENVELOPE_COUNT, DIGESTS_PER_NOISE_ENVELOPE)
VALID_ENTRY = STAGED_ENVELOPES[0].to_dict()
TRUNCATED_GZIP = gzip.compress(b"[]" * 100)[:-8]
CORRUPT_GZIP = gzip.compress(bytes(range(256)) * 8)[:40] + b"\xff" * 8
TAKEOVERS = [
    pytest.param(SEQUENCED_VERSION, VERSION, id="sequencer-dropped"),
    pytest.param(VERSION, SEQUENCED_VERSION, id="sequencer-added"),
    pytest.param(SEQUENCED_VERSION, RESEQUENCED_VERSION, id="sequencer-replaced"),
    pytest.param(VERSION, DIFFERENT_SIZE_VERSION, id="size-replaced"),
    pytest.param(
        SEQUENCED_VERSION, DIFFERENT_SIZE_VERSION, id="sequencer-dropped-and-size"
    ),
    pytest.param(VERSIONED_VERSION, VERSIONED_CHECKSUMMED_VERSION, id="checksum-added"),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION, VERSIONED_VERSION, id="checksum-dropped"
    ),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION,
        VERSIONED_COMPOSITE_VERSION,
        id="checksum-and-type-replaced",
    ),
    pytest.param(VERSIONED_VERSION, VERSIONED_COMPOSITE_VERSION, id="composite-added"),
    pytest.param(VERSION, NULL_VERSION, id="null-version-id-observed"),
]
REPLACED_COMPLETION_METADATA = [
    pytest.param(
        VERSIONED_VERSION,
        VERSIONED_CHECKSUMMED_VERSION,
        id="full-object-checksum-added-to-a-version-id-claim",
    ),
    pytest.param(
        VERSIONED_VERSION,
        VERSIONED_COMPOSITE_VERSION,
        id="composite-checksum-added-to-a-version-id-claim",
    ),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION,
        VERSIONED_VERSION,
        id="checksum-dropped-from-a-version-id-claim",
    ),
    pytest.param(SEQUENCED_VERSION, VERSION, id="sequencer-dropped"),
    pytest.param(SEQUENCED_VERSION, RESEQUENCED_VERSION, id="sequencer-replaced"),
    pytest.param(VERSION, SEQUENCED_VERSION, id="sequencer-added"),
    pytest.param(VERSION, DIFFERENT_SIZE_VERSION, id="size-replaced"),
]
KEPT_COMPLETION_CHECKSUMS = [
    pytest.param(CHECKSUMMED_VERSION, CHECKSUMMED_VERSION, id="full-object-kept"),
    pytest.param(COMPOSITE_VERSION, COMPOSITE_VERSION, id="composite-kept"),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION,
        VERSIONED_CHECKSUMMED_VERSION,
        id="full-object-kept-on-a-version-id-claim",
    ),
    pytest.param(
        VERSIONED_COMPOSITE_VERSION,
        VERSIONED_COMPOSITE_VERSION,
        id="composite-kept-on-a-version-id-claim",
    ),
]
COMPLETION_METADATA = REPLACED_COMPLETION_METADATA + KEPT_COMPLETION_CHECKSUMS
SORT_KEYS = [
    pytest.param(VERSIONED_VERSION, f"v:{VERSION_ID}", id="version-id"),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION, f"v:{VERSION_ID}", id="version-id-over-checksum"
    ),
    pytest.param(CHECKSUMMED_VERSION, f"s:sha256:{CHECKSUM.sha256}", id="checksum"),
    pytest.param(
        COMPOSITE_VERSION, f"s:sha256:{CHECKSUM.sha256}-3", id="composite-checksum"
    ),
    pytest.param(VERSION, "e:etag-1", id="etag"),
    pytest.param(NULL_VERSION, "e:etag-1", id="null-version-id"),
]
CHECKSUM_ATTRIBUTES = [
    pytest.param(CHECKSUMMED_VERSION, CHECKSUM.sha256, "FULL_OBJECT", id="full-object"),
    pytest.param(
        COMPOSITE_VERSION, f"{CHECKSUM.sha256}-3", "COMPOSITE", id="composite"
    ),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION,
        CHECKSUM.sha256,
        "FULL_OBJECT",
        id="version-id-and-full-object",
    ),
    pytest.param(
        VERSIONED_COMPOSITE_VERSION,
        f"{CHECKSUM.sha256}-3",
        "COMPOSITE",
        id="version-id-and-composite",
    ),
]
VERSIONS_WITHOUT_A_CHECKSUM = [
    pytest.param(VERSION, id="etag-only"),
    pytest.param(VERSIONED_VERSION, id="version-id"),
    pytest.param(SEQUENCED_VERSION, id="sequencer"),
]
VERSIONS_WITHOUT_A_VERSION_ID = [
    pytest.param(VERSION, id="etag-only"),
    pytest.param(NULL_VERSION, id="null-version-id"),
    pytest.param(CHECKSUMMED_VERSION, id="checksum"),
]
CHECKSUMMED_VERSIONS = [
    pytest.param(VERSIONED_CHECKSUMMED_VERSION, id="version-id-and-full-object"),
    pytest.param(CHECKSUMMED_VERSION, id="full-object"),
    pytest.param(COMPOSITE_VERSION, id="composite"),
    pytest.param(VERSIONED_COMPOSITE_VERSION, id="version-id-and-composite"),
]
STORED_VERSION_DETAILS = [
    pytest.param({}, None, None, id="none"),
    pytest.param({"versionId": VERSION_ID}, VERSION_ID, None, id="version-id"),
    pytest.param(
        {"checksumSha256": CHECKSUM.sha256, "checksumType": "FULL_OBJECT"},
        None,
        CHECKSUM,
        id="full-object-checksum",
    ),
    pytest.param(
        {"checksumSha256": f"{CHECKSUM.sha256}-3", "checksumType": "COMPOSITE"},
        None,
        COMPOSITE_CHECKSUM,
        id="composite-checksum",
    ),
    pytest.param(
        {
            "versionId": VERSION_ID,
            "checksumSha256": CHECKSUM.sha256,
            "checksumType": "FULL_OBJECT",
        },
        VERSION_ID,
        CHECKSUM,
        id="version-id-and-checksum",
    ),
]
NOT_BINARY_ENVELOPES = [
    pytest.param("[]", id="text"),
    pytest.param(7, id="number"),
    pytest.param(True, id="boolean"),
    pytest.param(None, id="null"),
    pytest.param(["a"], id="list"),
    pytest.param({"a": "b"}, id="map"),
    pytest.param({b"[]"}, id="binary-set"),
]
UNREADABLE_BINARY_ENVELOPES = [
    pytest.param(b"not gzip data", id="not-gzip"),
    pytest.param(b"", id="empty-binary"),
    pytest.param(TRUNCATED_GZIP, id="truncated-gzip"),
    pytest.param(CORRUPT_GZIP, id="corrupt-gzip"),
    pytest.param(gzipped("{not json"), id="gzip-of-invalid-json"),
    pytest.param(gzipped(""), id="gzip-of-nothing"),
    pytest.param(gzip.compress(b"\xff\xfe\xfd"), id="gzip-of-invalid-text"),
]
NOT_AN_ARRAY = [
    pytest.param({}, id="empty-object"),
    pytest.param({"id": "a"}, id="object"),
    pytest.param(VALID_ENTRY, id="a-single-envelope-instead-of-an-array"),
    pytest.param("", id="empty-text"),
    pytest.param("[]", id="text-that-looks-like-an-array"),
    pytest.param(7, id="number"),
    pytest.param(True, id="boolean"),
    pytest.param(None, id="null"),
]
REJECTED_ENTRIES = [
    pytest.param({}, id="empty-entry"),
    pytest.param({**VALID_ENTRY, "type": "Vanished"}, id="unknown-type"),
    pytest.param({**VALID_ENTRY, "occurredAt": "yesterday"}, id="unreadable-time"),
    pytest.param({**VALID_ENTRY, "occurredAt": "2026-01-15T12:00:00"}, id="naive-time"),
    pytest.param({**VALID_ENTRY, "schemaVersion": 2}, id="unsupported-version"),
    pytest.param({**VALID_ENTRY, "id": " "}, id="blank-id"),
    pytest.param({**VALID_ENTRY, "detail": []}, id="detail-that-is-not-an-object"),
    pytest.param(1, id="number"),
    pytest.param(None, id="null"),
    pytest.param("text", id="text"),
    pytest.param([], id="list"),
]
UNDECODABLE_LISTED_ITEMS = [
    pytest.param(without_attribute(listed_item(), "bucket"), id="bucket-missing"),
    pytest.param(without_attribute(listed_item(), "key"), id="key-missing"),
    pytest.param(without_attribute(listed_item(), "size"), id="size-missing"),
    pytest.param(without_attribute(listed_item(), "etag"), id="etag-missing"),
    pytest.param(without_attribute(listed_item(), "status"), id="status-missing"),
    pytest.param(
        without_attribute(listed_item(), "updatedAt"), id="completion-time-missing"
    ),
    pytest.param(listed_item(size="1024"), id="size-stored-as-text"),
    pytest.param(listed_item(size=True), id="size-stored-as-boolean"),
    pytest.param(listed_item(size=Decimal(-1)), id="size-negative"),
    pytest.param(listed_item(etag=" "), id="etag-blank"),
    pytest.param(listed_item(sequencer=7), id="sequencer-that-is-not-text"),
    pytest.param(listed_item(versionId=7), id="version-id-that-is-not-text"),
    pytest.param(listed_item(versionId=" "), id="version-id-blank"),
    pytest.param(
        listed_item(checksumSha256=CHECKSUM.sha256, checksumType="CRC32"),
        id="checksum-type-unknown",
    ),
    pytest.param(
        listed_item(checksumSha256=CHECKSUM.sha256, checksumType=7),
        id="checksum-type-that-is-not-text",
    ),
    pytest.param(
        listed_item(checksumSha256="not-a-digest", checksumType="FULL_OBJECT"),
        id="checksum-that-is-not-a-sha256-digest",
    ),
    pytest.param(listed_item(status="vanished"), id="status-unknown"),
    pytest.param(listed_item(status="processing"), id="status-still-processing"),
    pytest.param(listed_item(status="publishing"), id="status-still-publishing"),
    pytest.param(listed_item(updatedAt="yesterday"), id="completion-time-unreadable"),
    pytest.param(listed_item(updatedAt=7), id="completion-time-stored-as-a-number"),
    pytest.param(
        partitioned_listed_item(partition="2026"), id="partition-without-key-names"
    ),
    pytest.param(
        partitioned_listed_item(partition="2026", partitionKeys="year"),
        id="partition-key-names-stored-as-text",
    ),
    pytest.param(
        partitioned_listed_item(partition="2026", partitionKeys=[2026]),
        id="partition-key-names-that-are-not-text",
    ),
    pytest.param(
        partitioned_listed_item(partition="2026/10", partitionKeys=["year"]),
        id="fewer-key-names-than-values",
    ),
    pytest.param(
        partitioned_listed_item(partition="2026", partitionKeys=["year", "month"]),
        id="more-key-names-than-values",
    ),
    pytest.param(
        partitioned_listed_item(partition="2026/", partitionKeys=["year", "month"]),
        id="partition-value-empty",
    ),
    pytest.param(
        partitioned_listed_item(partition="2026/10", partitionKeys=["year", "year"]),
        id="duplicate-key-names",
    ),
    pytest.param(
        listed_item(partition="2026", partitionKeys=["year"]),
        id="partition-without-a-partition-table",
    ),
    pytest.param(
        listed_item(
            partition="2026", partitionKeys=["year"], partitionTable="inventory"
        ),
        id="partition-table-without-a-database",
    ),
    pytest.param(
        listed_item(partition="2026", partitionKeys=["year"], partitionTable=7),
        id="partition-table-that-is-not-text",
    ),
    pytest.param(
        listed_item(
            partition="2026",
            partitionKeys=["year"],
            partitionTable="example_db.rates",
        ),
        id="partition-table-of-another-table",
    ),
    pytest.param(
        listed_item(recordCountQuality="approximate", recordCount=Decimal(5)),
        id="count-quality-unknown-to-the-domain",
    ),
    pytest.param(listed_item(recordCountQuality=7), id="count-quality-not-text"),
    pytest.param(
        listed_item(recordCountQuality="exact"), id="exact-count-without-a-value"
    ),
    pytest.param(listed_item(recordCount=Decimal(5)), id="count-without-a-quality"),
    pytest.param(
        listed_item(recordCount=Decimal(0)), id="count-of-zero-without-a-quality"
    ),
    pytest.param(
        listed_item(recordCountQuality="unknown", recordCount=Decimal(5)),
        id="unknown-count-with-a-value",
    ),
    pytest.param(
        listed_item(recordCountQuality="exact", recordCount="100"),
        id="count-stored-as-text",
    ),
    pytest.param(
        listed_item(recordCountQuality="exact", recordCount=Decimal(-1)),
        id="count-negative",
    ),
]
FRACTIONAL_LISTED_ATTRIBUTES = [
    pytest.param({"size": Decimal("2048.5")}, id="size-with-a-fraction"),
    pytest.param({"size": Decimal("0.5")}, id="size-below-one"),
    pytest.param(
        {"size": Decimal("2048.000001")}, id="size-barely-above-a-whole-number"
    ),
    pytest.param(
        {"recordCountQuality": "exact", "recordCount": Decimal("100.5")},
        id="exact-count-with-a-fraction",
    ),
    pytest.param(
        {"recordCountQuality": "estimated", "recordCount": Decimal("0.5")},
        id="estimated-count-below-one",
    ),
]
PARTITIONS_WITH_SEVERAL_KEYS = [
    pytest.param(MONTHLY_PARTITION, id="two-keys"),
    pytest.param(
        PartitionRef(
            INVENTORY,
            ("region", "day", "tag"),
            ("eu west", "2026-01-15 12:00", "a=b#c é"),
        ),
        id="three-keys-with-special-characters",
    ),
]
SIZES_AND_COUNTS = [
    pytest.param(0, 0, id="zero"),
    pytest.param(2**31, 2**31, id="beyond-32-bits"),
    pytest.param(5 * 1024**4, 10**15, id="five-tebibytes-and-a-quadrillion-records"),
]
SAME_INSTANT_VERSIONS = [
    VERSION,
    REWRITTEN_VERSION,
    OTHER_BUCKET_VERSION,
    OTHER_KEY_VERSION,
]
MAXIMUM_OBJECT_KEY_BYTES = 1024
MAXIMUM_LENGTH_VERSION = ObjectVersion(
    object_key_of_bytes(MAXIMUM_OBJECT_KEY_BYTES), 1024, "etag-1"
)
PrepareObject = Callable[[DynamoReceiptStore], None]
UNREOPENABLE_OBJECTS = [
    pytest.param(hold, id="processing"),
    pytest.param(stage_while_held, id="publishing"),
] + [
    pytest.param(partial(complete_for_table, status=status), id=status.value)
    for status in STATUSES_OTHER_THAN_QUARANTINED
]
REOPENED_ITEMS = [
    pytest.param(
        VERSION,
        acquired_item(
            status="processing", table=INVENTORY.qualified_name, **REOPENED_INDEX
        ),
        id="etag-version",
    ),
    pytest.param(
        FULLY_DESCRIBED_VERSION,
        acquired_item(
            sk=f"v:{VERSION_ID}",
            status="processing",
            table=INVENTORY.qualified_name,
            **REOPENED_INDEX,
            sequencer=SEQUENCER,
            versionId=VERSION_ID,
            checksumSha256=CHECKSUM.sha256,
            checksumType="FULL_OBJECT",
            claimedObject=claimed_object_of(FULLY_DESCRIBED_VERSION),
        ),
        id="sequencer-version-id-and-checksum",
    ),
]
EXPIRING_IN_FLIGHT_ITEMS = [
    pytest.param(expired_claim_item(), id="processing"),
    pytest.param(publishing_item(gzipped_json([])), id="publishing"),
]
LostClaim = Callable[[DynamoReceiptStore, ManualClock], Claim]


def taken_over_holder(store: DynamoReceiptStore, clock: ManualClock) -> Claim:
    first_holder, _ = take_over(store, clock)

    return first_holder


def released_holder(store: DynamoReceiptStore, _clock: ManualClock) -> Claim:
    claim = acquired_claim(store)
    store.release(claim)

    return claim


def completed_holder(store: DynamoReceiptStore, _clock: ManualClock) -> Claim:
    claim = acquired_claim(store)
    complete_as_committed(store, claim)

    return claim


def never_claimed_holder(_store: DynamoReceiptStore, _clock: ManualClock) -> Claim:
    return HELD_CLAIM


def stage_too_large_envelopes(receipt_store: ReceiptStore, claim: Claim) -> None:
    receipt_store.stage(claim, TOO_LARGE_ENVELOPES)


CLAIMS_NO_LONGER_HELD = [
    pytest.param(taken_over_holder, id="taken-over-after-the-lease-expired"),
    pytest.param(released_holder, id="released"),
    pytest.param(completed_holder, id="completed"),
    pytest.param(never_claimed_holder, id="never-claimed"),
]
CLAIMS_WITHOUT_A_TOKEN = [
    pytest.param(Claim.busy(VERSION), id="busy"),
    pytest.param(Claim.finalized(VERSION), id="finalized"),
]


class TestDynamoReceiptStore(ReceiptStoreContract):
    @pytest.fixture
    def receipt_store(self, table: Table, clock: ManualClock) -> ReceiptStore:
        return DynamoReceiptStore(table, clock)

    def envelopes_too_large_to_stage(self) -> tuple[Envelope, ...]:
        return TOO_LARGE_ENVELOPES


class TestDynamoReceiptStoreTooLargeEnvelopes:
    def test_the_envelopes_compress_beyond_the_staging_limit_but_fit_in_an_item(
        self,
    ) -> None:
        compressed_size = staged_payload_size(TOO_LARGE_ENVELOPES)

        assert STAGING_LIMIT_BYTES < compressed_size < ITEM_LIMIT_BYTES


class TestDynamoReceiptStoreClaimItems:
    def test_an_acquired_claim_stores_the_object_and_the_lease_without_an_expiry(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = store.claim(VERSION, LEASE)

        assert raw_item(table) == acquired_item(
            status="processing",
            token=token_of(claim),
            leaseUntil=milliseconds_since_epoch(START + LEASE),
        )

    def test_a_claim_stores_the_sequencer_when_the_version_has_one(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(SEQUENCED_VERSION, LEASE)

        assert raw_item(table)["sequencer"] == SEQUENCER

    def test_a_claim_stores_no_sequencer_when_the_version_has_none(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(VERSION, LEASE)

        assert "sequencer" not in raw_item(table)

    def test_the_sequencer_is_not_part_of_the_sort_key(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(SEQUENCED_VERSION, LEASE)

        item = raw_item(table, VERSION)

        assert item["sk"] == VERSION.generation
        assert stored_item_count(table) == 1

    @pytest.mark.parametrize(("version", "sort_key"), SORT_KEYS)
    def test_the_sort_key_is_the_typed_generation_of_the_claimed_version(
        self,
        table: Table,
        store: DynamoReceiptStore,
        version: ObjectVersion,
        sort_key: str,
    ) -> None:
        store.claim(version, LEASE)

        assert stored_sort_keys(table) == [sort_key]

    def test_a_claim_stores_the_version_id_when_the_version_has_one(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(VERSIONED_VERSION, LEASE)

        assert raw_item(table, VERSIONED_VERSION)["versionId"] == VERSION_ID

    @pytest.mark.parametrize("version", VERSIONS_WITHOUT_A_VERSION_ID)
    def test_a_claim_stores_no_version_id_when_the_version_has_none(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        store.claim(version, LEASE)

        assert "versionId" not in raw_item(table, version)

    @pytest.mark.parametrize(
        ("version", "digest", "checksum_type"), CHECKSUM_ATTRIBUTES
    )
    def test_a_claim_stores_the_checksum_verbatim_with_its_type(
        self,
        table: Table,
        store: DynamoReceiptStore,
        version: ObjectVersion,
        digest: str,
        checksum_type: str,
    ) -> None:
        store.claim(version, LEASE)

        assert stored_checksum(raw_item(table, version)) == {
            "checksumSha256": digest,
            "checksumType": checksum_type,
        }

    @pytest.mark.parametrize("version", VERSIONS_WITHOUT_A_CHECKSUM)
    def test_a_claim_stores_no_checksum_when_the_version_has_none(
        self, table: Table, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        store.claim(version, LEASE)

        item = raw_item(table, version)
        assert "checksumSha256" not in item
        assert "checksumType" not in item

    def test_the_lease_end_is_stored_in_epoch_milliseconds(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        clock.advance(QUARTER_SECOND)

        store.claim(VERSION, LEASE)

        assert raw_item(table)["leaseUntil"] == milliseconds_since_epoch(
            START + QUARTER_SECOND + LEASE
        )

    def test_a_claim_stores_no_expiry_under_the_default_ttl(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(VERSION, LEASE)

        assert EXPIRY_ATTRIBUTE not in raw_item(table)

    def test_a_claim_stores_no_expiry_under_a_custom_ttl(
        self, table: Table, clock: ManualClock
    ) -> None:
        DynamoReceiptStore(table, clock, ttl=CUSTOM_TTL).claim(VERSION, LEASE)

        assert EXPIRY_ATTRIBUTE not in raw_item(table)

    def test_versions_of_one_object_are_stored_under_one_partition_key(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(VERSION, LEASE)
        store.claim(REWRITTEN_VERSION, LEASE)

        first = raw_item(table, VERSION)
        second = raw_item(table, REWRITTEN_VERSION)

        assert first["pk"] == second["pk"] == object_partition_key(KEY)
        assert (first["sk"], second["sk"]) == ("e:etag-1", "e:etag-2")

    @pytest.mark.parametrize(
        "other",
        [
            pytest.param(OTHER_KEY_VERSION, id="another-key"),
            pytest.param(OTHER_BUCKET_VERSION, id="another-bucket"),
        ],
    )
    def test_another_object_is_stored_under_another_partition_key(
        self, table: Table, store: DynamoReceiptStore, other: ObjectVersion
    ) -> None:
        store.claim(VERSION, LEASE)
        store.claim(other, LEASE)

        assert raw_item(table, other)["pk"] == object_partition_key(other.key)
        assert raw_item(table, other)["pk"] != raw_item(table, VERSION)["pk"]

    def test_a_claim_stores_no_staged_envelopes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(VERSION, LEASE)

        assert "pendingEnvelopes" not in raw_item(table)


class TestDynamoReceiptStoreTokens:
    def test_the_token_is_128_bits_of_lowercase_hex(
        self, store: DynamoReceiptStore
    ) -> None:
        claim = store.claim(VERSION, LEASE)

        assert TOKEN_PATTERN.fullmatch(token_of(claim))

    def test_the_returned_token_is_the_stored_token(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = store.claim(VERSION, LEASE)

        assert raw_item(table)["token"] == token_of(claim)

    def test_every_claim_gets_a_fresh_token(self, store: DynamoReceiptStore) -> None:
        first = acquired_claim(store, VERSION)
        second = acquired_claim(store, OTHER_KEY_VERSION)

        assert token_of(first) != token_of(second)

    def test_a_takeover_stores_the_new_token_and_lease_without_an_expiry(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        first, second = take_over(store, clock)

        assert raw_item(table) == acquired_item(
            status="processing",
            token=token_of(second),
            leaseUntil=milliseconds_since_epoch(clock.now() + LEASE),
        )
        assert token_of(first) != token_of(second)

    def test_a_takeover_keeps_the_publishing_status_and_the_staged_envelopes(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        holder = acquired_claim(store)
        store.stage(holder, STAGED_ENVELOPES)
        clock.advance(LEASE + ONE_SECOND)

        store.claim(VERSION, LEASE)

        item = raw_item(table)
        assert item["status"] == "publishing"
        assert json.loads(staged_json(item)) == STAGED_PAYLOAD


class TestDynamoReceiptStoreInFlightExpiry:
    @pytest.mark.parametrize("seeded", EXPIRING_IN_FLIGHT_ITEMS)
    def test_a_takeover_removes_an_expiry_left_on_the_in_flight_item(
        self, table: Table, store: DynamoReceiptStore, seeded: StoredItem
    ) -> None:
        table.put_item(Item=seeded)

        acquired_claim(store)

        assert EXPIRY_ATTRIBUTE not in raw_item(table)

    def test_a_claim_after_a_reopen_stores_no_expiry(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine(store)
        store.reopen(VERSION)

        acquired_claim(store)

        assert EXPIRY_ATTRIBUTE not in raw_item(table)

    def test_staging_leaves_no_expiry(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), STAGED_ENVELOPES)

        assert EXPIRY_ATTRIBUTE not in raw_item(table)

    def test_releasing_leaves_no_expiry(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.release(acquired_claim(store))

        assert EXPIRY_ATTRIBUTE not in raw_item(table)


class TestDynamoReceiptStoreStagedItems:
    def test_staging_marks_the_object_as_publishing_and_keeps_the_lease(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        before = raw_item(table)

        store.stage(claim, STAGED_ENVELOPES)

        after = raw_item(table)
        assert after["status"] == "publishing"
        assert after["token"] == before["token"]
        assert after["leaseUntil"] == before["leaseUntil"]

    def test_staged_envelopes_are_stored_as_binary_gzip(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), STAGED_ENVELOPES)

        item = raw_item(table)

        assert isinstance(item["pendingEnvelopes"], Binary)
        assert json.loads(staged_json(item)) == STAGED_PAYLOAD

    def test_staged_envelopes_are_compressed_with_a_zero_timestamp(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), STAGED_ENVELOPES)

        compressed = stored_bytes(raw_item(table)["pendingEnvelopes"])

        assert compressed[4:8] == UNSET_GZIP_TIMESTAMP

    def test_staged_envelopes_are_stored_as_compact_json(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), STAGED_ENVELOPES)

        stored_text = staged_json(raw_item(table))

        assert stored_text == json.dumps(json.loads(stored_text), separators=(",", ":"))

    def test_staging_nothing_stores_an_empty_array(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), ())

        item = raw_item(table)

        assert item["status"] == "publishing"
        assert staged_json(item) == "[]"

    def test_staging_again_replaces_the_stored_envelopes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        store.stage(claim, STAGED_ENVELOPES)

        store.stage(claim, REPLACEMENT_ENVELOPES)

        assert json.loads(staged_json(raw_item(table))) == REPLACEMENT_PAYLOAD


class TestDynamoReceiptStoreCompletedItems:
    @pytest.mark.parametrize(("receipt", "stored"), RECEIPT_DETAILS)
    def test_completion_leaves_the_object_its_expiry_and_the_receipt_details(
        self,
        table: Table,
        store: DynamoReceiptStore,
        receipt: Receipt,
        stored: Mapping[str, object],
    ) -> None:
        claim = acquired_claim(store)
        store.stage(claim, STAGED_ENVELOPES)

        store.complete(claim, receipt)

        assert raw_item(table) == completed_item(
            updatedAt=COMPLETED_AT_TEXT, **partition_attributes_of(receipt), **stored
        )

    def test_a_multi_key_partition_stores_key_names_beside_joined_values(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        receipt = Receipt(VERSION, ReceiptStatus.COMMITTED, MONTHLY_PARTITION)

        store.complete(acquired_claim(store), receipt)

        item = raw_item(table)
        assert item["partitionKeys"] == ["year", "month"]
        assert item["partition"] == "2026/10"

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_completion_without_details_stores_only_the_final_status_and_the_time(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        store.complete(acquired_claim(store), Receipt(VERSION, status))

        assert raw_item(table) == completed_item(
            status=status.value, updatedAt=COMPLETED_AT_TEXT
        )

    def test_completion_removes_the_token_the_lease_and_the_staged_envelopes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        store.stage(claim, STAGED_ENVELOPES)

        store.complete(claim, Receipt(VERSION, ReceiptStatus.COMMITTED))

        item = raw_item(table)
        assert "token" not in item
        assert "leaseUntil" not in item
        assert "pendingEnvelopes" not in item

    def test_completion_refreshes_the_expiry(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        clock.advance(ONE_MONTH)

        store.complete(claim, Receipt(VERSION, ReceiptStatus.COMMITTED))

        assert raw_item(table)[EXPIRY_ATTRIBUTE] == seconds_since_epoch(
            START + ONE_MONTH + DEFAULT_TTL
        )

    def test_completion_refreshes_the_expiry_by_the_custom_ttl(
        self, table: Table, clock: ManualClock
    ) -> None:
        custom = DynamoReceiptStore(table, clock, ttl=CUSTOM_TTL)
        claim = acquired_claim(custom)
        clock.advance(ONE_MONTH)

        custom.complete(claim, Receipt(VERSION, ReceiptStatus.COMMITTED))

        assert raw_item(table)[EXPIRY_ATTRIBUTE] == seconds_since_epoch(
            START + ONE_MONTH + CUSTOM_TTL
        )


class TestDynamoReceiptStoreCompletionTime:
    @pytest.mark.parametrize(("elapsed", "expected"), COMPLETION_TIMES)
    def test_completion_stores_the_store_clock_as_fixed_width_utc_text(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        elapsed: timedelta,
        expected: str,
    ) -> None:
        claim = acquired_claim(store)
        clock.advance(elapsed)
        receipt = Receipt(
            VERSION, ReceiptStatus.COMMITTED, completed_at=START - ONE_MONTH
        )

        store.complete(claim, receipt)

        assert raw_item(table)["updatedAt"] == expected


class TestDynamoReceiptStoreIndexKeys:
    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_receipt_with_a_table_is_indexed_by_table_status_and_completion_time(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        status: ReceiptStatus,
    ) -> None:
        claim = acquired_claim(store)
        clock.advance(COMPLETION_DELAY)

        store.complete(claim, Receipt(VERSION, status, table=INVENTORY))

        assert index_attributes(raw_item(table)) == {
            "gsi1pk": f"TABLE#example_db.inventory#{status.value}",
            "gsi1sk": index_sort_key(COMPLETION_DELAY_TEXT, KEY),
        }

    @pytest.mark.parametrize("partition", RECEIPTS_WITHOUT_A_TABLE)
    def test_a_receipt_without_a_table_has_no_index_attributes(
        self, table: Table, store: DynamoReceiptStore, partition: PartitionRef | None
    ) -> None:
        claim = acquired_claim(store)

        store.complete(claim, Receipt(VERSION, ReceiptStatus.COMMITTED, partition))

        assert index_attributes(raw_item(table)) == {}

    def test_a_claimed_object_has_no_index_attributes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        acquired_claim(store)

        assert index_attributes(raw_item(table)) == {}

    def test_a_publishing_object_has_no_index_attributes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.stage(acquired_claim(store), STAGED_ENVELOPES)

        assert index_attributes(raw_item(table)) == {}

    @pytest.mark.usefixtures("rejecting_oversized_index_keys")
    def test_an_object_key_of_the_maximum_length_is_completed_and_listed(
        self, store: DynamoReceiptStore
    ) -> None:
        complete_for_table(store, MAXIMUM_LENGTH_VERSION)

        listed = listed_versions(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [MAXIMUM_LENGTH_VERSION]

    def test_the_index_sort_key_stays_below_the_key_size_limit_for_the_longest_object_key(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_for_table(store, MAXIMUM_LENGTH_VERSION)

        stored_sort_key = str(raw_item(table, MAXIMUM_LENGTH_VERSION)["gsi1sk"])

        assert len(stored_sort_key.encode()) < INDEX_KEY_LIMIT_BYTES


class TestDynamoReceiptStoreRefusedStaging:
    def test_a_staging_refused_as_too_large_leaves_the_stored_item_untouched(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        before = raw_item(table)

        with pytest.raises(StagedEnvelopesTooLarge):
            store.stage(claim, TOO_LARGE_ENVELOPES)

        assert raw_item(table) == before

    @pytest.mark.parametrize("lose_claim", CLAIMS_NO_LONGER_HELD)
    def test_oversized_envelopes_staged_on_a_claim_no_longer_held_are_fenced(
        self, store: DynamoReceiptStore, clock: ManualClock, lose_claim: LostClaim
    ) -> None:
        claim = lose_claim(store, clock)

        fenced = fenced_by(stage_too_large_envelopes, store, claim)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("lose_claim", CLAIMS_NO_LONGER_HELD)
    def test_a_fenced_staging_of_oversized_envelopes_leaves_the_stored_items_untouched(
        self,
        table: Table,
        store: DynamoReceiptStore,
        clock: ManualClock,
        lose_claim: LostClaim,
    ) -> None:
        claim = lose_claim(store, clock)
        before = stored_items(table)

        fenced_by(stage_too_large_envelopes, store, claim)

        assert stored_items(table) == before


class TestDynamoReceiptStoreReopenedItems:
    @pytest.mark.parametrize(("version", "expected"), REOPENED_ITEMS)
    def test_reopening_a_fully_completed_quarantine_leaves_a_released_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        version: ObjectVersion,
        expected: RawItem,
    ) -> None:
        quarantine_with_every_detail(store, version)

        store.reopen(version)

        assert stored_items(table) == [expected]

    def test_reopening_a_quarantined_item_still_held_mid_lease_removes_the_holder(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=expired_claim_item(
                status="quarantined",
                leaseUntil=milliseconds_since_epoch(START + LEASE),
                pendingEnvelopes=gzipped_json([]),
            )
        )

        store.reopen(VERSION)

        assert stored_items(table) == [acquired_item(status="processing")]

    def test_releasing_removes_the_token_and_the_lease_but_keeps_the_status(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.release(acquired_claim(store))

        assert raw_item(table) == acquired_item(status="processing")

    def test_releasing_a_staged_object_keeps_its_status_and_envelopes(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store)
        store.stage(claim, STAGED_ENVELOPES)
        staged = stored_bytes(raw_item(table)["pendingEnvelopes"])

        store.release(claim)

        item = raw_item(table)
        assert item["status"] == "publishing"
        assert stored_bytes(item["pendingEnvelopes"]) == staged
        assert "token" not in item
        assert "leaseUntil" not in item


class TestDynamoReceiptStoreFailedClaims:
    def test_a_claim_refused_for_a_held_object_leaves_the_stored_item_untouched(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        acquired_claim(store)
        before = raw_item(table)

        store.claim(VERSION, LEASE)

        assert raw_item(table) == before

    def test_a_claim_refused_for_a_final_object_leaves_the_stored_item_untouched(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        finalized_claim(store)
        before = raw_item(table)

        store.claim(VERSION, LEASE)

        assert raw_item(table) == before

    @pytest.mark.parametrize("status", LIVE_STATUSES)
    def test_a_refused_claim_is_busy_when_the_object_is_still_being_processed(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            refuse_next_write(
                stubber,
                expired_claim_item(status=status.value, leaseUntil=LIVE_LEASE_END),
            )

            claim = store.claim(VERSION, LEASE)

            stubber.assert_no_pending_responses()
        assert claim == Claim.busy(VERSION)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_refused_claim_is_finalized_with_the_receipt_the_refusal_returned(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            refuse_next_write(stubber, finalized_item(status))

            claim = store.claim(VERSION, LEASE)

            stubber.assert_no_pending_responses()
        assert claim == Claim.finalized(VERSION, final_receipt=stamped_receipt(status))

    def test_a_refused_claim_is_busy_when_the_refusal_returns_no_item(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            refuse_next_write(stubber)

            claim = store.claim(VERSION, LEASE)

            stubber.assert_no_pending_responses()
        assert claim == Claim.busy(VERSION)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_refused_claim_whose_returned_item_is_undecodable_is_reported_with_the_keys(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        undecodable = without_attribute(finalized_item(status), "updatedAt")
        with Stubber(table.meta.client) as stubber:
            refuse_next_write(stubber, undecodable)

            with pytest.raises(StateError) as raised:
                store.claim(VERSION, LEASE)

        assert str(raised.value).startswith(location_of(undecodable))
        assert raised.value.__cause__ is not None

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_refused_write_is_fenced_without_re_reading_the_item(
        self, table: Table, store: DynamoReceiptStore, operation: ClaimOperation
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            if reads_before_writing(operation):
                stubber.add_response("get_item", {})
            refuse_next_write(stubber)

            fenced = fenced_by(operation, store, HELD_CLAIM)

            stubber.assert_no_pending_responses()
        assert fenced.version == VERSION


class TestDynamoReceiptStoreRequests:
    def test_an_acquired_claim_is_one_conditional_write(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        store.claim(VERSION, LEASE)

        assert [request.operation for request in recorded_requests] == ["UpdateItem"]
        assert "ConditionExpression" in recorded_requests[0].parameters

    def test_a_refused_claim_makes_no_request_besides_the_conditional_update(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        acquired_claim(store)
        recorded_requests.clear()

        store.claim(VERSION, LEASE)

        assert operations_of(recorded_requests) == ["UpdateItem"]
        assert recorded_requests[0].parameters["Key"] == item_key(VERSION)

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_every_write_is_one_conditional_update_after_the_reads_it_needs(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        operation: ClaimOperation,
    ) -> None:
        claim = acquired_claim(store)
        recorded_requests.clear()

        operation(store, claim)

        assert operations_of(recorded_requests) == requests_of_a_write(operation)
        assert "ConditionExpression" in recorded_requests[-1].parameters

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_fenced_write_makes_no_further_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        operation: ClaimOperation,
    ) -> None:
        acquired_claim(store)
        recorded_requests.clear()

        fenced_by(operation, store, HELD_CLAIM)

        assert operations_of(recorded_requests) == requests_of_a_write(operation)

    def test_envelopes_compressing_to_exactly_the_limit_are_staged_with_one_conditional_write(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        claim = acquired_claim(store)
        recorded_requests.clear()

        store.stage(claim, envelopes_compressing_to(STAGING_LIMIT_BYTES))

        assert [request.operation for request in recorded_requests] == ["UpdateItem"]
        assert "ConditionExpression" in recorded_requests[0].parameters

    def test_oversized_envelopes_on_a_held_claim_are_checked_with_a_consistent_read_only(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        claim = acquired_claim(store)
        recorded_requests.clear()

        with pytest.raises(StagedEnvelopesTooLarge):
            store.stage(claim, TOO_LARGE_ENVELOPES)

        assert [request.operation for request in recorded_requests] == ["GetItem"]
        assert recorded_requests[0].parameters["ConsistentRead"] is True
        assert recorded_requests[0].parameters["Key"] == item_key(VERSION)


class TestDynamoReceiptStoreWithoutRequests:
    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize("claim", CLAIMS_WITHOUT_A_TOKEN)
    def test_a_claim_without_a_token_is_fenced_without_any_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        operation: ClaimOperation,
        claim: Claim,
    ) -> None:
        fenced = fenced_by(operation, store, claim)

        assert fenced.version == VERSION
        assert recorded_requests == []

    @pytest.mark.parametrize("claim", CLAIMS_WITHOUT_A_TOKEN)
    def test_oversized_envelopes_on_a_claim_without_a_token_are_fenced_without_any_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        claim: Claim,
    ) -> None:
        fenced = fenced_by(stage_too_large_envelopes, store, claim)

        assert fenced.version == VERSION
        assert recorded_requests == []

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_receipt_for_another_version_is_fenced_without_any_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        other: ObjectVersion,
    ) -> None:
        fenced = fenced_by(complete_with_receipt_for(other), store, HELD_CLAIM)

        assert fenced.version == VERSION
        assert recorded_requests == []


class TestDynamoReceiptStoreClaimMetadata:
    @pytest.mark.parametrize(("first", "second"), TAKEOVERS)
    def test_a_takeover_stores_the_metadata_of_the_claiming_version(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        take_over(store, clock, first, second)

        assert stored_metadata(raw_item(table, second)) == metadata_of(second)

    def test_a_takeover_by_a_version_without_a_sequencer_removes_the_sequencer(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        take_over(store, clock, SEQUENCED_VERSION, VERSION)

        assert "sequencer" not in raw_item(table)

    def test_a_takeover_by_another_sequencer_replaces_the_sequencer(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        take_over(store, clock, SEQUENCED_VERSION, RESEQUENCED_VERSION)

        assert raw_item(table)["sequencer"] == RESEQUENCED_VERSION.sequencer

    @pytest.mark.parametrize(("first", "second"), TAKEOVERS)
    def test_a_claim_after_a_release_stores_the_metadata_of_the_claiming_version(
        self,
        table: Table,
        store: DynamoReceiptStore,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        store.release(acquired_claim(store, first))

        acquired_claim(store, second)

        assert stored_metadata(raw_item(table, second)) == metadata_of(second)

    def test_a_claim_after_a_release_by_a_version_without_a_sequencer_removes_it(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.release(acquired_claim(store, SEQUENCED_VERSION))

        acquired_claim(store, VERSION)

        assert "sequencer" not in raw_item(table)

    def test_a_takeover_of_a_staged_object_replaces_the_sequencer_and_keeps_the_envelopes(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        holder = acquired_claim(store, SEQUENCED_VERSION)
        store.stage(holder, STAGED_ENVELOPES)
        clock.advance(LEASE + ONE_SECOND)

        acquired_claim(store, VERSION)

        item = raw_item(table)
        assert "sequencer" not in item
        assert json.loads(staged_json(item)) == STAGED_PAYLOAD

    def test_a_takeover_by_a_version_without_a_checksum_removes_the_checksum(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        take_over(store, clock, VERSIONED_CHECKSUMMED_VERSION, VERSIONED_VERSION)

        item = raw_item(table, VERSIONED_VERSION)
        assert "checksumSha256" not in item
        assert "checksumType" not in item
        assert item["versionId"] == VERSION_ID

    def test_a_takeover_by_another_checksum_replaces_the_digest_and_the_type(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        take_over(
            store, clock, VERSIONED_CHECKSUMMED_VERSION, VERSIONED_COMPOSITE_VERSION
        )

        assert stored_checksum(raw_item(table, VERSIONED_VERSION)) == {
            "checksumSha256": f"{CHECKSUM.sha256}-3",
            "checksumType": "COMPOSITE",
        }

    def test_a_claim_after_a_release_by_a_version_without_a_checksum_removes_it(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.release(acquired_claim(store, VERSIONED_CHECKSUMMED_VERSION))

        acquired_claim(store, VERSIONED_VERSION)

        item = raw_item(table, VERSIONED_VERSION)
        assert "checksumSha256" not in item
        assert "checksumType" not in item

    def test_a_takeover_removes_a_version_id_and_a_checksum_left_by_an_earlier_claim(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=expired_claim_item(
                versionId=VERSION_ID,
                checksumSha256=CHECKSUM.sha256,
                checksumType="FULL_OBJECT",
            )
        )

        acquired_claim(store, VERSION)

        assert VERSION_ATTRIBUTES.isdisjoint(raw_item(table))

    def test_a_takeover_of_a_staged_object_drops_the_checksum_and_keeps_the_envelopes(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        holder = acquired_claim(store, VERSIONED_CHECKSUMMED_VERSION)
        store.stage(holder, STAGED_ENVELOPES)
        clock.advance(LEASE + ONE_SECOND)

        acquired_claim(store, VERSIONED_VERSION)

        item = raw_item(table, VERSIONED_VERSION)
        assert "checksumSha256" not in item
        assert json.loads(staged_json(item)) == STAGED_PAYLOAD


class TestDynamoReceiptStoreCompletionMetadata:
    @pytest.mark.parametrize(("claimed", "completed"), COMPLETION_METADATA)
    def test_a_listed_receipt_carries_the_metadata_of_the_version_it_was_completed_with(
        self,
        store: DynamoReceiptStore,
        claimed: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt = Receipt(completed, ReceiptStatus.COMMITTED, table=INVENTORY)

        store.complete(acquired_claim(store, claimed), receipt)

        [listed] = listed_receipts(store, INVENTORY, ReceiptStatus.COMMITTED)
        assert asdict(listed.version) == asdict(completed)

    @pytest.mark.parametrize(("claimed", "completed"), COMPLETION_METADATA)
    def test_the_stored_item_carries_the_metadata_of_the_version_it_was_completed_with(
        self,
        table: Table,
        store: DynamoReceiptStore,
        claimed: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        store.complete(
            acquired_claim(store, claimed), Receipt(completed, ReceiptStatus.COMMITTED)
        )

        assert stored_metadata(raw_item(table, completed)) == metadata_of(completed)

    @pytest.mark.parametrize(("claimed", "completed"), REPLACED_COMPLETION_METADATA)
    def test_a_fenced_completion_leaves_the_metadata_of_the_current_claim_untouched(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        claimed: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        first_holder, _ = take_over(store, clock, claimed, claimed)

        fenced_by(complete_with_receipt_for(completed), store, first_holder)

        assert stored_metadata(raw_item(table, claimed)) == metadata_of(claimed)


class TestDynamoReceiptStoreLeaseBoundary:
    def test_a_claim_one_millisecond_after_the_lease_end_takes_the_object_over(
        self, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        acquired_claim(store)
        clock.advance(LEASE + ONE_MILLISECOND)

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED


class TestDynamoReceiptStoreEmptyObjects:
    def test_a_zero_byte_object_is_claimed_staged_and_completed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        claim = acquired_claim(store, ZERO_BYTE_VERSION)
        store.stage(claim, STAGED_ENVELOPES)

        store.complete(claim, Receipt(ZERO_BYTE_VERSION, ReceiptStatus.COMMITTED))

        assert raw_item(table, ZERO_BYTE_VERSION)["size"] == 0
        assert store.claim(ZERO_BYTE_VERSION, LEASE) == Claim.finalized(
            ZERO_BYTE_VERSION,
            final_receipt=Receipt(
                ZERO_BYTE_VERSION, ReceiptStatus.COMMITTED, completed_at=START
            ),
        )


class TestDynamoReceiptStoreUnreadableStagedEnvelopes:
    @pytest.mark.parametrize("pending", NOT_BINARY_ENVELOPES)
    def test_staged_envelopes_that_are_not_binary_raise_an_event_error(
        self,
        table: Table,
        store: DynamoReceiptStore,
        pending: TableAttributeValueTypeDef,
    ) -> None:
        table.put_item(Item=publishing_item(pending))

        with pytest.raises(EventError):
            store.claim(VERSION, LEASE)

    @pytest.mark.parametrize("pending", UNREADABLE_BINARY_ENVELOPES)
    def test_staged_envelopes_that_cannot_be_decoded_raise_a_chained_event_error(
        self, table: Table, store: DynamoReceiptStore, pending: bytes
    ) -> None:
        table.put_item(Item=publishing_item(pending))

        with pytest.raises(EventError) as raised:
            store.claim(VERSION, LEASE)

        assert raised.value.__cause__ is not None

    @pytest.mark.parametrize("payload", NOT_AN_ARRAY)
    def test_staged_envelopes_that_are_not_an_array_raise_an_event_error(
        self, table: Table, store: DynamoReceiptStore, payload: object
    ) -> None:
        table.put_item(Item=publishing_item(gzipped_json(payload)))

        with pytest.raises(EventError):
            store.claim(VERSION, LEASE)

    @pytest.mark.parametrize("entry", REJECTED_ENTRIES)
    def test_a_staged_entry_that_is_not_an_envelope_raises_an_event_error(
        self, table: Table, store: DynamoReceiptStore, entry: object
    ) -> None:
        table.put_item(Item=publishing_item(gzipped_json([entry])))

        with pytest.raises(EventError):
            store.claim(VERSION, LEASE)

    def test_one_rejected_entry_among_valid_ones_raises_an_event_error(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=publishing_item(gzipped_json([VALID_ENTRY, {}])))

        with pytest.raises(EventError):
            store.claim(VERSION, LEASE)


class TestDynamoReceiptStoreInfrastructureFailures:
    def test_a_throttled_claim_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error("update_item", THROTTLING)

            with pytest.raises(ClientError) as raised:
                store.claim(VERSION, LEASE)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_throttled_write_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore, operation: ClaimOperation
    ) -> None:
        throttle_every(table, "UpdateItem")

        with pytest.raises(ClientError) as raised:
            operation(store, HELD_CLAIM)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    def test_a_throttled_read_of_the_write_evidence_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        throttle_every(table, "GetItem")

        with pytest.raises(ClientError) as raised:
            complete_as_committed(store, HELD_CLAIM)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    def test_a_throttled_listing_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error("query", THROTTLING)

            with pytest.raises(ClientError) as raised:
                list(store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED))

        assert raised.value.response["Error"]["Code"] == THROTTLING

    def test_a_throttled_later_page_of_a_listing_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        first = listed_item(1)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            stubber.add_client_error("query", THROTTLING)
            listing = store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)

            next(listing)

            with pytest.raises(ClientError) as raised:
                next(listing)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    @pytest.mark.parametrize("failing", ["get_item", "update_item"])
    def test_a_throttled_reopen_is_not_swallowed(
        self, table: Table, store: DynamoReceiptStore, failing: str
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            if failing == "update_item":
                re_read_status(stubber, ReceiptStatus.QUARANTINED)
            stubber.add_client_error(failing, THROTTLING)

            with pytest.raises(ClientError) as raised:
                store.reopen(VERSION)

        assert raised.value.response["Error"]["Code"] == THROTTLING


class TestDynamoReceiptStoreListingRequests:
    @pytest.mark.parametrize("limit", NON_POSITIVE_LIMITS)
    def test_a_limit_below_one_is_refused_before_any_request(
        self, table: Table, store: DynamoReceiptStore, limit: int
    ) -> None:
        with Stubber(table.meta.client), pytest.raises(ValueError):
            store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED, limit)

    def test_listing_makes_no_request_until_it_is_consumed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        with Stubber(table.meta.client):
            listing = store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)

        assert isinstance(listing, Iterator)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_listing_queries_the_status_index_of_the_table_newest_first(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query", query_page([]), expected_params=listing_request(status)
            )

            listed = list(store.receipts_for_table(INVENTORY, status))

            stubber.assert_no_pending_responses()
        assert listed == []

    @pytest.mark.parametrize("limit", [1, 2, 25])
    def test_a_limited_listing_asks_for_no_more_than_the_limit_in_a_page(
        self, table: Table, store: DynamoReceiptStore, limit: int
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query",
                query_page([]),
                expected_params=listing_request(limit=limit),
            )

            list(store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED, limit))

            stubber.assert_no_pending_responses()

    def test_a_listing_continues_each_page_after_the_last_key_of_the_one_before(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        first, second = listed_item(1), listed_item(2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query",
                query_page([first], continuation=first),
                expected_params=listing_request(),
            )
            stubber.add_response(
                "query",
                query_page([second]),
                expected_params=listing_request(after=first),
            )

            listed = listed_keys(
                store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)
            )

            stubber.assert_no_pending_responses()
        assert listed == [version_numbered(1).key.key, version_numbered(2).key.key]

    def test_a_listing_reads_one_page_when_one_receipt_is_consumed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        first, second = listed_item(1), listed_item(2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query", query_page([first, second], continuation=second)
            )
            listing = store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)

            consumed = next(listing)

            stubber.assert_no_pending_responses()
        assert consumed.version == version_numbered(1)

    def test_a_limited_listing_stops_after_the_limit_without_another_request(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        first, second = listed_item(1), listed_item(2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            stubber.add_response("query", query_page([second], continuation=second))

            listed = list(
                store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED, limit=2)
            )

            stubber.assert_no_pending_responses()
        assert listed_keys(listed) == [
            version_numbered(1).key.key,
            version_numbered(2).key.key,
        ]

    def test_a_limited_listing_stops_within_a_page_without_decoding_the_rest(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        wanted = listed_item(1)
        undecodable = without_attribute(listed_item(2), "size")
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query", query_page([wanted, undecodable], continuation=undecodable)
            )

            listed = list(
                store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED, limit=1)
            )

            stubber.assert_no_pending_responses()
        assert listed_keys(listed) == [version_numbered(1).key.key]

    def test_a_limited_listing_continues_past_an_empty_page(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        stored = listed_item(1)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response(
                "query",
                query_page([], continuation=stored),
                expected_params=listing_request(limit=1),
            )
            stubber.add_response(
                "query",
                query_page([stored]),
                expected_params=listing_request(limit=1, after=stored),
            )

            listed = list(
                store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED, limit=1)
            )

            stubber.assert_no_pending_responses()
        assert listed_keys(listed) == [version_numbered(1).key.key]


class TestDynamoReceiptStoreUndecodableListings:
    @pytest.mark.parametrize("item", UNDECODABLE_LISTED_ITEMS)
    def test_an_undecodable_listed_item_is_reported_with_its_keys_and_cause(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            list(store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED))

        assert str(raised.value).startswith(f"{location_of(item)}: ")
        assert raised.value.__cause__ is not None

    def test_receipts_before_an_undecodable_one_are_still_listed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_for_table(store)
        older = "2026-01-14T12:00:00.000000Z"
        table.put_item(
            Item=listed_item(1, updatedAt="yesterday", gsi1sk=f"{older}#older")
        )
        listing = store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)

        first = next(listing)

        assert first.version == VERSION
        with pytest.raises(StateError):
            next(listing)

    def test_an_undecodable_item_of_another_status_is_never_reached(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=listed_item(
                1,
                status="quarantined",
                gsi1pk=QUARANTINED_INDEX["gsi1pk"],
                size="1024",
            )
        )
        complete_for_table(store)

        listed = listed_versions(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [VERSION]


class TestDynamoReceiptStoreListedReceipts:
    @pytest.mark.parametrize(
        ("attributes", "version_id", "checksum"), STORED_VERSION_DETAILS
    )
    def test_a_listed_item_rebuilds_the_version_id_and_the_checksum_it_stores(
        self,
        table: Table,
        store: DynamoReceiptStore,
        attributes: StoredItem,
        version_id: str | None,
        checksum: ObjectChecksum | None,
    ) -> None:
        table.put_item(Item=listed_item(**attributes))

        [receipt] = listed_receipts(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert receipt.version.version_id == version_id
        assert receipt.version.checksum == checksum

    @pytest.mark.parametrize("version", CHECKSUMMED_VERSIONS)
    def test_a_listed_receipt_keeps_the_checksum_and_its_type_it_was_completed_with(
        self, store: DynamoReceiptStore, version: ObjectVersion
    ) -> None:
        complete_for_table(store, version)

        [receipt] = listed_receipts(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert receipt.version.checksum == version.checksum
        assert receipt.version.generation == version.generation

    @pytest.mark.parametrize("partition", PARTITIONS_WITH_SEVERAL_KEYS)
    def test_a_listed_receipt_keeps_a_partition_with_several_keys(
        self, store: DynamoReceiptStore, partition: PartitionRef
    ) -> None:
        receipt = Receipt(VERSION, ReceiptStatus.COMMITTED, partition, table=INVENTORY)
        store.complete(acquired_claim(store), receipt)

        listed = listed_receipts(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [replace(receipt, completed_at=START)]

    @pytest.mark.parametrize(("size", "count"), SIZES_AND_COUNTS)
    def test_a_listed_receipt_keeps_a_size_and_a_count_beyond_32_bits(
        self, store: DynamoReceiptStore, size: int, count: int
    ) -> None:
        version = ObjectVersion(KEY, size, "etag-1")
        receipt = Receipt(
            version,
            ReceiptStatus.COMMITTED,
            record_count=RecordCount.exact(count),
            table=INVENTORY,
        )
        store.complete(acquired_claim(store, version), receipt)

        listed = listed_receipts(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [replace(receipt, completed_at=START)]

    def test_receipts_completed_at_the_same_instant_under_different_keys_are_all_listed(
        self, store: DynamoReceiptStore
    ) -> None:
        versions = [version_numbered(number) for number in range(2)]
        for version in versions:
            complete_for_table(store, version)

        listed = listed_versions(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert len(listed) == len(versions)
        assert set(listed) == set(versions)

    def test_receipts_completed_at_the_same_instant_are_all_listed(
        self, store: DynamoReceiptStore
    ) -> None:
        for version in SAME_INSTANT_VERSIONS:
            complete_for_table(store, version)

        listed = listed_versions(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert len(listed) == len(SAME_INSTANT_VERSIONS)
        assert set(listed) == set(SAME_INSTANT_VERSIONS)

    def test_the_limit_applies_to_receipts_completed_at_the_same_instant(
        self, store: DynamoReceiptStore
    ) -> None:
        for version in SAME_INSTANT_VERSIONS:
            complete_for_table(store, version)

        listed = listed_versions(store, INVENTORY, ReceiptStatus.COMMITTED, limit=3)

        assert len(set(listed)) == 3
        assert set(listed) <= set(SAME_INSTANT_VERSIONS)


class TestDynamoReceiptStoreReopening:
    @pytest.mark.parametrize("prepare", UNREOPENABLE_OBJECTS)
    def test_a_refused_reopen_leaves_the_stored_item_untouched(
        self, table: Table, store: DynamoReceiptStore, prepare: PrepareObject
    ) -> None:
        prepare(store)
        before = raw_item(table)

        reopened = store.reopen(VERSION)

        assert reopened is False
        assert raw_item(table) == before

    @pytest.mark.parametrize(
        ("prepare", "expected_operations"),
        [
            pytest.param(quarantine, ["GetItem", "UpdateItem"], id="reopened"),
            pytest.param(hold, ["GetItem"], id="refused"),
        ],
    )
    def test_reopening_reads_the_item_consistently_and_updates_it_once_if_quarantined(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        prepare: PrepareObject,
        expected_operations: list[str],
    ) -> None:
        prepare(store)
        recorded_requests.clear()

        store.reopen(VERSION)

        assert operations_of(recorded_requests) == expected_operations
        assert recorded_requests[0].parameters["Key"] == item_key(VERSION)
        assert recorded_requests[0].parameters["ConsistentRead"] is True
        assert all(
            "ConditionExpression" in request.parameters
            for request in recorded_requests[1:]
        )

    def test_reopening_an_unknown_version_creates_no_item(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        reopened = store.reopen(VERSION)

        assert reopened is False
        assert stored_items(table) == []

    def test_a_completion_after_a_reopen_carries_none_of_the_old_outcome(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        quarantine_with_every_detail(store)
        store.reopen(VERSION)

        store.complete(acquired_claim(store), Receipt(VERSION, ReceiptStatus.COMMITTED))

        assert stored_items(table) == [
            completed_item(status="committed", updatedAt=COMPLETED_AT_TEXT)
        ]

    def test_a_whole_lifecycle_through_a_reopen_never_deletes_an_item(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        quarantine_with_every_detail(store)
        store.reopen(VERSION)
        store.release(acquired_claim(store))
        complete_as_committed(store, acquired_claim(store))

        assert "DeleteItem" not in operations_of(recorded_requests)

    def test_a_reopened_object_quarantined_again_is_indexed_once_with_its_new_time(
        self, table: Table, clock: ManualClock, store: DynamoReceiptStore
    ) -> None:
        quarantine(store)
        store.reopen(VERSION)
        clock.advance(COMPLETION_DELAY)

        quarantine(store)

        listed = listed_receipts(store, INVENTORY, ReceiptStatus.QUARANTINED)
        assert [receipt.completed_at for receipt in listed] == [
            START + COMPLETION_DELAY
        ]
        assert index_attributes(raw_item(table)) == {
            "gsi1pk": QUARANTINED_INDEX["gsi1pk"],
            "gsi1sk": index_sort_key(COMPLETION_DELAY_TEXT, KEY),
        }


class TestDynamoReceiptStoreStagingLimit:
    def test_envelopes_compressing_to_exactly_the_limit_are_staged(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        envelopes = envelopes_compressing_to(STAGING_LIMIT_BYTES)
        claim = acquired_claim(store)

        store.stage(claim, envelopes)

        item = raw_item(table)
        assert item["status"] == "publishing"
        assert len(stored_bytes(item["pendingEnvelopes"])) == STAGING_LIMIT_BYTES

    def test_envelopes_compressing_one_byte_beyond_the_limit_are_refused(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        envelopes = envelopes_compressing_to(STAGING_LIMIT_BYTES + 1)
        claim = acquired_claim(store)
        before = raw_item(table)

        with pytest.raises(StagedEnvelopesTooLarge):
            store.stage(claim, envelopes)

        assert raw_item(table) == before


class TestDynamoReceiptStoreFractionalNumbers:
    @pytest.mark.parametrize("attributes", FRACTIONAL_LISTED_ATTRIBUTES)
    def test_a_fractional_number_in_a_listed_item_is_refused_instead_of_truncated(
        self, table: Table, store: DynamoReceiptStore, attributes: StoredItem
    ) -> None:
        item = listed_item(**attributes)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            list(store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED))

        assert str(raised.value).startswith(f"{location_of(item)}: ")

    def test_a_whole_number_stored_with_a_zero_fraction_is_still_read(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(
            Item=listed_item(
                size=Decimal("2048.0"),
                recordCountQuality="exact",
                recordCount=Decimal("100.0"),
            )
        )

        (listed,) = store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)

        assert listed.version.size == 2048
        assert listed.record_count == RecordCount.exact(100)


LIVE_LEASE_END = milliseconds_since_epoch(START + LEASE)


def finalized_item(status: ReceiptStatus) -> StoredItem:
    return without_attribute(
        without_attribute(
            expired_claim_item(status=status.value, updatedAt=COMPLETED_AT_TEXT),
            "token",
        ),
        "leaseUntil",
    )


def stamped_receipt(status: ReceiptStatus) -> Receipt:
    return Receipt(VERSION, status, completed_at=START)


class TestDynamoReceiptStoreReentrantRequests:
    @pytest.fixture(autouse=True)
    def other_requests_during_every_build(
        self,
        table: Table,
        store: DynamoReceiptStore,
        interrupt_expression_builds: Callable[[Callable[[], object]], None],
    ) -> None:
        def other_requests() -> None:
            list(store.receipts_for_table(RATES, ReceiptStatus.COMMITTED))
            store.reopen(OTHER_KEY_VERSION)
            table.meta.client.describe_table(TableName=TABLE_NAME)

        interrupt_expression_builds(other_requests)

    def test_an_unclaimed_object_is_claimed(self, store: DynamoReceiptStore) -> None:
        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_an_expired_lease_is_taken_over(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=expired_claim_item())

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert token_of(claim) != FORGED_TOKEN
        assert raw_item(table)["token"] == token_of(claim)

    def test_a_live_lease_is_refused_and_left_untouched(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=expired_claim_item(leaseUntil=LIVE_LEASE_END))
        before = raw_item(table)

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY
        assert raw_item(table) == before

    @pytest.mark.parametrize("status", FINAL_STATUSES, ids=lambda status: status.value)
    def test_a_finalized_object_is_refused_and_left_untouched(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        table.put_item(Item=finalized_item(status))
        before = raw_item(table)

        claim = store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED
        assert claim.final_receipt == stamped_receipt(status)
        assert raw_item(table) == before

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_the_holder_may_act(
        self, table: Table, store: DynamoReceiptStore, operation: ClaimOperation
    ) -> None:
        table.put_item(Item=expired_claim_item(leaseUntil=LIVE_LEASE_END))

        operation(store, HELD_CLAIM)

        assert raw_item(table) != expired_claim_item(leaseUntil=LIVE_LEASE_END)

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_claim_no_longer_held_is_fenced_and_leaves_the_object_untouched(
        self, table: Table, store: DynamoReceiptStore, operation: ClaimOperation
    ) -> None:
        table.put_item(Item=expired_claim_item(token=OTHER_HOLDER_TOKEN))
        before = raw_item(table)

        fenced = fenced_by(operation, store, HELD_CLAIM)

        assert fenced.version == VERSION
        assert raw_item(table) == before

    def test_a_quarantined_object_is_reopened(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=finalized_item(ReceiptStatus.QUARANTINED))

        assert store.reopen(VERSION) is True
        assert raw_item(table)["status"] == "processing"

    @pytest.mark.parametrize(
        "status", STATUSES_OTHER_THAN_QUARANTINED, ids=lambda status: status.value
    )
    def test_an_object_that_is_not_quarantined_is_not_reopened(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        table.put_item(Item=finalized_item(status))
        before = raw_item(table)

        assert store.reopen(VERSION) is False
        assert raw_item(table) == before

    def test_receipts_of_a_status_are_listed(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=listed_item(0))
        table.put_item(
            Item=listed_item(
                1, status="quarantined", gsi1pk=QUARANTINED_INDEX["gsi1pk"]
            )
        )
        table.put_item(Item=listed_item(2, gsi1pk=RATES_COMMITTED_PARTITION))

        listed = listed_versions(store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [version_numbered(0)]
