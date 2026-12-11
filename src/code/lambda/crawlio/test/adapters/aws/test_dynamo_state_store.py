import gzip
import json
import random
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Barrier, Lock

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import Binary, TypeSerializer
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError
from botocore.model import OperationModel
from botocore.stub import Stubber
from crawlio.adapters.aws.dynamo_state_store import DynamoStateStore
from crawlio.adapters.aws.dynamo_state_store import (
    RememberedSchema as DynamoRememberedSchema,
)
from crawlio.domain.events import Provenance
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    DecimalType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectVersion,
    PartitionRef,
    TableRef,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
    RunSummary,
    StateError,
)
from crawlio.ports.state_store import StateStore
from moto import mock_aws
from moto.core.botocore_stubber import BotocoreStubber
from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource, Table
from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef

from ...contracts.state_store_contract import (
    ARCHIVED_SNAPSHOT,
    BARRIER_TIMEOUT_SECONDS,
    BUCKET,
    CHANGE_VARIANTS,
    COLUMN_ADDED,
    COLUMN_MISSING,
    INLINE_SNAPSHOT,
    INVENTORY,
    LATER_OBJECT,
    LISTING_STATUSES,
    MOMENT,
    NOVEMBER,
    OCTOBER,
    OTHER_PROVENANCE,
    PARTITION_KEYS,
    PROVENANCE,
    PROVENANCE_VARIANTS,
    RATES,
    READER_UNSAFE_REASON,
    RUN_CAUSE,
    RUN_ERROR,
    RUN_ID,
    RUN_OUTCOMES,
    RUN_SUMMARY,
    SAMPLE_KEY,
    SAMPLE_OBJECT,
    SCHEMA,
    SCHEMA_WITH_QUANTITY,
    SEQUENCED_SAMPLE_OBJECT,
    SWITCH_INTERVAL,
    TYPE_WIDENED,
    UNKNOWN_RUN_ID,
    UNTYPED_CHANGE,
    ContendedAdd,
    RememberedSchema,
    StateStoreContract,
    change_ids,
    change_record,
    change_stamped,
    fall_back_local_time,
    in_new_york,
    minutes_after,
    partition_in,
    registered_partition,
    run_record,
    winning_change_of,
)

RawItem = Mapping[str, object]
StoredItem = dict[str, TableAttributeValueTypeDef]

TABLE_NAME = "crawlio-state"
SERIALIZER = TypeSerializer()
INVENTORY_PK = "TABLE#example_db.inventory"
RATES_PK = "TABLE#example_db.rates"
PARTITIONS_PK = "PART#example_db.inventory"
STATUS_INDEX = "gsi1"
MOMENT_TEXT = "2026-01-15T12:00:00.000000Z"
FIVE_MINUTES_LATER_TEXT = "2026-01-15T12:05:00.000000Z"
SIX_MINUTES_LATER_TEXT = "2026-01-15T12:06:00.000000Z"
SEVEN_MINUTES_LATER_TEXT = "2026-01-15T12:07:00.000000Z"
ONE_MINUTE_EARLIER_TEXT = "2026-01-15T11:59:00.000000Z"
MICROSECOND_MOMENT_TEXT = "2026-01-15T12:00:00.123456Z"
FIRST_PASS_OF_REPEATED_HOUR_TEXT = "2026-11-01T05:30:00.000000Z"
SECOND_PASS_OF_REPEATED_HOUR_TEXT = "2026-11-01T06:30:00.000000Z"
SCHEMA_SORT_KEY = f"SCHEMA#{SCHEMA.fingerprint()}"
CHANGE_SORT_PREFIX = "CHANGE#"
GUARD_SORT_PREFIX = "CHANGEID#"
CHANGE_SORT_KEY = f"{CHANGE_SORT_PREFIX}{MOMENT_TEXT}#change-1"
GUARD_SORT_KEY = f"{GUARD_SORT_PREFIX}change-1"
OCTOBER_SORT_KEY = "2026/10"
RUN_PK = f"RUN#{RUN_ID}"
RUN_SORT_KEY = "SUMMARY"
SEQUENCER = "0055AED6DCD90281E5"
THROTTLING = "ThrottlingException"
VALIDATION_FAILURE = "ValidationException"
TRANSACTION_CANCELED = "TransactionCanceledException"
TRANSACT_WRITE_ITEMS = "TransactWriteItems"
PUT_ITEM = "PutItem"
GET_ITEM = "GetItem"
EXPRESSION_ATTRIBUTES = (
    "KeyConditionExpression",
    "FilterExpression",
    "ConditionExpression",
    "UpdateExpression",
    "ProjectionExpression",
)
NAME_PLACEHOLDER = re.compile(r"#\w+")
VALUE_PLACEHOLDER = re.compile(r":\w+")
CONDITION_FAILED = "ConditionalCheckFailed"
ITEM_IS_ABSENT = "attribute_not_exists(pk)"
CONCURRENT_ADDERS = 16
CONTENDED_ROUNDS = 10
UNREADABLE_TEXT = "yesterday"
NOT_A_HIVE_TYPE = "not-a-type"
NOT_GZIP = b"not gzip data"
NOT_AN_S3_URI = "somewhere-else"
COMMENTED_SCHEMA = Schema(
    (Column.of("id", "string", "primary key"), Column.of("price", "double"))
)
SAMPLE_OBJECT_ITEM = {
    "bucket": BUCKET,
    "key": SAMPLE_KEY.key,
    "size": 2048,
    "etag": "etag-1",
}
SEQUENCED_SAMPLE_OBJECT_ITEM = {**SAMPLE_OBJECT_ITEM, "sequencer": SEQUENCER}
WITHOUT_ETAG_OBJECT_ITEM = {
    name: value for name, value in SAMPLE_OBJECT_ITEM.items() if name != "etag"
}
WITHOUT_SIZE_OBJECT_ITEM = {
    name: value for name, value in SAMPLE_OBJECT_ITEM.items() if name != "size"
}
SAMPLE_OBJECT_SIZES = [
    pytest.param(0, id="empty"),
    pytest.param(2**31, id="beyond-32-bits"),
    pytest.param(5 * 1024**4, id="five-tebibytes"),
]
ROUND_TRIPPED_TYPES = [
    pytest.param("decimal(38,18)", id="widest-decimal"),
    pytest.param("varchar(255)", id="varchar"),
    pytest.param("char(1)", id="char"),
    pytest.param("map<string,array<struct<a:int,b:decimal(3,1)>>>", id="nested-map"),
    pytest.param("struct<a:struct<b:array<int>>,c:string>", id="nested-struct"),
]
SCHEMA_ITEM: StoredItem = {
    "pk": INVENTORY_PK,
    "sk": SCHEMA_SORT_KEY,
    "columns": [
        {"name": "id", "type": "string"},
        {"name": "price", "type": "decimal(10,2)"},
        {"name": "tags", "type": "array<string>"},
        {"name": "dimensions", "type": "struct<width:int,height:int>"},
    ],
    "firstSeenAt": MOMENT_TEXT,
    "firstSeenObject": SAMPLE_OBJECT_ITEM,
}
APPLIED_ACTIONS = {
    "requested": EvolutionAction.APPLY.value,
    "effective": EvolutionAction.APPLY.value,
}
CHANGE_ENTRY: StoredItem = {
    "kind": ChangeKind.COLUMN_ADDED.value,
    "path": "discount",
    "observedType": "double",
    **APPLIED_ACTIONS,
}
CHANGE_ITEM: StoredItem = {
    "pk": INVENTORY_PK,
    "sk": CHANGE_SORT_KEY,
    "changeId": "change-1",
    "status": "proposed",
    "changes": [CHANGE_ENTRY],
    "observedFingerprint": SCHEMA_WITH_QUANTITY.fingerprint(),
    "sampleObject": SAMPLE_OBJECT_ITEM,
    "createdAt": MOMENT_TEXT,
    "gsi1pk": "STATUS#proposed",
    "gsi1sk": MOMENT_TEXT,
}
GUARD_ITEM: StoredItem = {
    "pk": INVENTORY_PK,
    "sk": GUARD_SORT_KEY,
    "changeId": "change-1",
    "createdAt": MOMENT_TEXT,
}
BASE_CHANGE_ID = "change-0"
BASE_FINGERPRINT = "base-fingerprint-1"
PROVENANCE_ITEM: StoredItem = {
    "mode": "active",
    "origin": "notification",
    "correlationId": "message-1",
}
STAMP_ITEM: StoredItem = {
    "provenance": PROVENANCE_ITEM,
    "baseChangeId": BASE_CHANGE_ID,
    "baseFingerprint": BASE_FINGERPRINT,
}
RUN_SUMMARY_ITEM: StoredItem = {
    "scope": "recent",
    "applied": True,
    "status": "succeeded",
    "succeeded": 6,
    "failed": 0,
    "outcomes": {},
}
RUN_ITEM: StoredItem = {
    "pk": RUN_PK,
    "sk": RUN_SORT_KEY,
    "kind": "reconcile",
    "table": "example_db.inventory",
    "startedAt": MOMENT_TEXT,
    "finishedAt": SEVEN_MINUTES_LATER_TEXT,
    "summary": RUN_SUMMARY_ITEM,
}
PARTITION_ITEM: StoredItem = {
    "pk": PARTITIONS_PK,
    "sk": OCTOBER_SORT_KEY,
    "partitionKeys": ["year", "month"],
    "status": "registered",
    "location": "s3://example-lake/lake/inventory/year=2026/month=10/",
    "updatedAt": MOMENT_TEXT,
}
BULKY_SNAPSHOT = InlineSnapshot.of(random.Random(7).randbytes(150_000).hex())
BULKY_PADDING = "padding" * 20_000
BULKY_COUNT = 12
VERSION_ID = "version-1"
BASE_VERSION_ID = "7"
TARGET_FINGERPRINT = "target-fingerprint-1"
SHA256_DIGEST = "LPJNul+wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ="
FULL_OBJECT_CHECKSUM = ObjectChecksum(SHA256_DIGEST, ChecksumType.FULL_OBJECT)
COMPOSITE_CHECKSUM = ObjectChecksum(f"{SHA256_DIGEST}-3", ChecksumType.COMPOSITE)
LEGACY_GENERATION = "e:etag-1"


@dataclass(frozen=True, slots=True)
class TypedObject:
    version: ObjectVersion
    generation: str
    attributes: Mapping[str, str]


TYPED_OBJECTS = [
    pytest.param(
        TypedObject(
            ObjectVersion(SAMPLE_KEY, 2048, "etag-1", version_id=VERSION_ID),
            f"v:{VERSION_ID}",
            {"versionId": VERSION_ID},
        ),
        id="version-id",
    ),
    pytest.param(
        TypedObject(
            ObjectVersion(SAMPLE_KEY, 2048, "etag-1", checksum=FULL_OBJECT_CHECKSUM),
            f"s:sha256:{SHA256_DIGEST}",
            {"checksumSha256": SHA256_DIGEST, "checksumType": "FULL_OBJECT"},
        ),
        id="full-object-checksum",
    ),
    pytest.param(
        TypedObject(
            ObjectVersion(SAMPLE_KEY, 2048, "etag-1", checksum=COMPOSITE_CHECKSUM),
            f"s:sha256:{SHA256_DIGEST}-3",
            {"checksumSha256": f"{SHA256_DIGEST}-3", "checksumType": "COMPOSITE"},
        ),
        id="composite-checksum",
    ),
    pytest.param(
        TypedObject(
            ObjectVersion(
                SAMPLE_KEY,
                2048,
                "etag-1",
                version_id=VERSION_ID,
                checksum=FULL_OBJECT_CHECKSUM,
            ),
            f"v:{VERSION_ID}",
            {
                "versionId": VERSION_ID,
                "checksumSha256": SHA256_DIGEST,
                "checksumType": "FULL_OBJECT",
            },
        ),
        id="version-id-and-checksum",
    ),
    pytest.param(
        TypedObject(SAMPLE_OBJECT, LEGACY_GENERATION, {}),
        id="etag-only",
    ),
]


def create_state_table(resource: DynamoDBServiceResource) -> Table:
    return resource.create_table(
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
                "IndexName": STATUS_INDEX,
                "KeySchema": [
                    {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                    {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def table(aws_session: boto3.Session) -> Iterator[Table]:
    with mock_aws():
        yield create_state_table(aws_session.resource("dynamodb"))


@pytest.fixture
def store(table: Table) -> DynamoStateStore:
    return DynamoStateStore(table)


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


@dataclass(frozen=True, slots=True)
class WireRequest:
    operation: str
    body: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class WirePut:
    table_name: str
    item: Mapping[str, object]
    condition: str | None


@pytest.fixture
def wire_requests(table: Table) -> list[WireRequest]:
    requests: list[WireRequest] = []

    def record(
        model: OperationModel, params: Mapping[str, object], **_: object
    ) -> None:
        body = params["body"]
        assert isinstance(body, bytes)
        requests.append(WireRequest(model.name, json.loads(body)))

    table.meta.client.meta.events.register_first("before-call.*.*", record)

    return requests


@pytest.fixture
def frequent_thread_switches() -> Iterator[None]:
    original_interval = sys.getswitchinterval()
    sys.setswitchinterval(SWITCH_INTERVAL)
    yield
    sys.setswitchinterval(original_interval)


@pytest.fixture
def linearizable_moto(monkeypatch: pytest.MonkeyPatch) -> None:
    one_request_at_a_time = Lock()
    serve_request = BotocoreStubber.__call__

    def serve_alone(
        stubber: BotocoreStubber, event_name: str, request: object, **kwargs: object
    ) -> AWSResponse | None:
        with one_request_at_a_time:
            return serve_request(stubber, event_name, request, **kwargs)

    monkeypatch.setattr(BotocoreStubber, "__call__", serve_alone)


def resolved_condition(put: Mapping[str, object]) -> str | None:
    expression = put.get("ConditionExpression")
    if expression is None:
        return None
    assert isinstance(expression, str)
    names = put.get("ExpressionAttributeNames", {})
    assert isinstance(names, dict)
    for placeholder, name in names.items():
        expression = expression.replace(placeholder, name)
    values = put.get("ExpressionAttributeValues", {})
    assert isinstance(values, dict)
    for placeholder, value in values.items():
        assert list(value) == ["S"]
        expression = expression.replace(placeholder, value["S"])

    return expression


def alternatives_of(condition: str | None) -> set[str]:
    assert condition is not None
    wrapped = condition.startswith("(") and condition.endswith(")")

    return set((condition[1:-1] if wrapped else condition).split(" OR "))


def put_with_sort_key(puts: Sequence[WirePut], sort_key: str) -> WirePut:
    return next(put for put in puts if put.item["sk"] == {"S": sort_key})


def wire_put(transact_item: object) -> WirePut:
    assert isinstance(transact_item, dict)
    assert list(transact_item) == ["Put"]
    put = transact_item["Put"]

    return WirePut(put["TableName"], put["Item"], resolved_condition(put))


def puts_of_the_only_transaction(requests: Sequence[WireRequest]) -> list[WirePut]:
    assert [request.operation for request in requests] == [TRANSACT_WRITE_ITEMS]
    transact_items = requests[0].body["TransactItems"]
    assert isinstance(transact_items, list)

    return [wire_put(transact_item) for transact_item in transact_items]


def written_items(puts: Sequence[WirePut]) -> list[str]:
    return sorted(json.dumps(put.item, sort_keys=True) for put in puts)


def wired_items(*items: StoredItem) -> list[str]:
    return sorted(json.dumps(wire(item), sort_keys=True) for item in items)


def cancel_transaction(stubber: Stubber, reason_codes: Sequence[str]) -> None:
    reasons = [{"Code": code} for code in reason_codes]
    stubber.add_client_error(
        "transact_write_items",
        service_error_code=TRANSACTION_CANCELED,
        modeled_fields={"CancellationReasons": reasons} if reasons else None,
    )


def contending_adds(change_id: str, minutes_apart: int) -> list[ChangeRecord]:
    return [
        change_record(change_id, created_at=minutes_after(number * minutes_apart))
        for number in range(CONCURRENT_ADDERS)
    ]


def race_to_add_all(
    store: DynamoStateStore, executor: Executor, contenders: Sequence[ChangeRecord]
) -> list[ContendedAdd]:
    start = Barrier(len(contenders), timeout=BARRIER_TIMEOUT_SECONDS)

    def add_once_every_contender_is_ready(change: ChangeRecord) -> ContendedAdd:
        start.wait()

        return ContendedAdd(change, store.add_change(change))

    futures = [
        executor.submit(add_once_every_contender_is_ready, change)
        for change in contenders
    ]

    return [future.result() for future in futures]


@dataclass(frozen=True, slots=True)
class ContendedWrite:
    change: ChangeRecord
    was_stored: bool


def was_recorded(store: DynamoStateStore, change: ChangeRecord) -> bool:
    try:
        store.record_change(change)
    except StateError:
        return False

    return True


def race_to_write_all(
    store: DynamoStateStore,
    executor: Executor,
    contenders: Sequence[ChangeRecord],
    writes: Sequence[Callable[[DynamoStateStore, ChangeRecord], bool]],
) -> list[ContendedWrite]:
    start = Barrier(len(contenders), timeout=BARRIER_TIMEOUT_SECONDS)

    def write_once_every_contender_is_ready(
        number: int, change: ChangeRecord
    ) -> ContendedWrite:
        start.wait()

        return ContendedWrite(change, writes[number % len(writes)](store, change))

    futures = [
        executor.submit(write_once_every_contender_is_ready, number, change)
        for number, change in enumerate(contenders)
    ]

    return [future.result() for future in futures]


def raw_item(table: Table, partition_key: str, sort_key: str) -> RawItem:
    key = {"pk": partition_key, "sk": sort_key}

    return table.get_item(Key=key, ConsistentRead=True)["Item"]


def raw_items(table: Table, partition_key: str) -> list[RawItem]:
    response = table.query(
        KeyConditionExpression=Key("pk").eq(partition_key), ConsistentRead=True
    )

    return list(response["Items"])


def raw_items_with_prefix(
    table: Table, partition_key: str, sort_prefix: str
) -> list[RawItem]:
    response = table.query(
        KeyConditionExpression=Key("pk").eq(partition_key)
        & Key("sk").begins_with(sort_prefix),
        ConsistentRead=True,
    )

    return list(response["Items"])


def raw_change_items(table: Table) -> list[RawItem]:
    return raw_items_with_prefix(table, INVENTORY_PK, CHANGE_SORT_PREFIX)


def raw_guard_items(table: Table) -> list[RawItem]:
    return raw_items_with_prefix(table, INVENTORY_PK, GUARD_SORT_PREFIX)


def put_raw(table: Table, item: StoredItem) -> None:
    table.put_item(Item=item)


def without(item: StoredItem, *names: str) -> StoredItem:
    return {name: value for name, value in item.items() if name not in names}


def run_item_with_summary(summary: StoredItem) -> StoredItem:
    return {**RUN_ITEM, "summary": summary}


def run_item_with(**attributes: TableAttributeValueTypeDef) -> StoredItem:
    return {**RUN_ITEM, **attributes}


def run_item_with_summary_attributes(
    **attributes: TableAttributeValueTypeDef,
) -> StoredItem:
    return run_item_with_summary({**RUN_SUMMARY_ITEM, **attributes})


def run_item_without_summary_attributes(*names: str) -> StoredItem:
    return run_item_with_summary(without(RUN_SUMMARY_ITEM, *names))


def scanned_items(table: Table) -> list[RawItem]:
    items = table.scan(ConsistentRead=True)["Items"]

    return sorted(items, key=lambda item: (str(item["pk"]), str(item["sk"])))


def stored_bytes(value: object) -> bytes:
    assert isinstance(value, Binary)

    return SERIALIZER.serialize(value)["B"]


def indexed_items(table: Table, status_partition: str) -> list[RawItem]:
    response = table.query(
        IndexName=STATUS_INDEX,
        KeyConditionExpression=Key("gsi1pk").eq(status_partition),
    )

    return list(response["Items"])


def indexed_count(table: Table) -> int:
    return table.scan(IndexName=STATUS_INDEX)["Count"]


def dynamo_store(state_store: StateStore) -> DynamoStateStore:
    assert isinstance(state_store, DynamoStateStore)

    return state_store


def wire(item: RawItem) -> dict[str, object]:
    return {name: SERIALIZER.serialize(value) for name, value in item.items()}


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


def stored_changes(store: DynamoStateStore, table: Table, count: int) -> list[RawItem]:
    for number in range(1, count + 1):
        store.record_change(
            change_record(f"change-{number}", created_at=minutes_after(number))
        )

    return raw_change_items(table)


def stored_partitions(
    store: DynamoStateStore, table: Table, count: int
) -> list[RawItem]:
    for number in range(1, count + 1):
        store.save_partition(registered_partition(("2026", f"{number:02d}")))

    return raw_items(table, PARTITIONS_PK)


def bulky_change(number: int) -> ChangeRecord:
    status = ChangeStatus.APPLIED if number == BULKY_COUNT else ChangeStatus.PROPOSED

    return replace(
        change_record(
            f"change-{number:02d}", status=status, created_at=minutes_after(number)
        ),
        previous_snapshot=BULKY_SNAPSHOT,
    )


def bulky_partition(number: int) -> PartitionState:
    status = (
        PartitionStatus.QUARANTINED
        if number == BULKY_COUNT
        else PartitionStatus.REGISTERED
    )
    partition = PartitionRef(INVENTORY, PARTITION_KEYS, ("2026", f"{number:02d}"))
    location = S3Location(BUCKET, f"{BULKY_PADDING}{number:02d}/")

    return PartitionState(partition, status, location, None, MOMENT)


def spans_several_pages(table: Table, partition_key: str) -> bool:
    response = table.query(
        KeyConditionExpression=Key("pk").eq(partition_key), ConsistentRead=True
    )

    return "LastEvaluatedKey" in response


def record_bulky_changes(store: DynamoStateStore, table: Table) -> list[ChangeRecord]:
    changes = [bulky_change(number) for number in range(1, BULKY_COUNT + 1)]
    for change in changes:
        store.record_change(change)
    assert spans_several_pages(table, INVENTORY_PK)

    return changes


def save_bulky_partitions(
    store: DynamoStateStore, table: Table
) -> list[PartitionState]:
    states = [bulky_partition(number) for number in range(1, BULKY_COUNT + 1)]
    for state in states:
        store.save_partition(state)
    assert spans_several_pages(table, PARTITIONS_PK)

    return states


def applied(schema_change: SchemaChange) -> ResolvedChange:
    return ResolvedChange(schema_change, EvolutionAction.APPLY, EvolutionAction.APPLY)


def baselined(
    change_id: str = "change-1", status: ChangeStatus = ChangeStatus.APPLYING
) -> ChangeRecord:
    return replace(
        change_record(change_id, status=status),
        base_version_id=BASE_VERSION_ID,
        target_fingerprint=TARGET_FINGERPRINT,
    )


def stored_entries(table: Table) -> list[RawItem]:
    changes = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)["changes"]
    assert isinstance(changes, list)

    return changes


def message_of_failure(action: Callable[[], object]) -> str:
    with pytest.raises(StateError) as raised:
        action()

    return str(raised.value)


@dataclass(frozen=True, slots=True)
class ObjectSite:
    attribute: str
    sort_key: str
    legacy_item: StoredItem
    remember: Callable[[DynamoStateStore, ObjectVersion], None]
    read: Callable[[DynamoStateStore], ObjectVersion]


def remember_first_seen(store: DynamoStateStore, version: ObjectVersion) -> None:
    store.remember_schema(INVENTORY, SCHEMA, version, MOMENT)


def read_first_seen(store: DynamoStateStore) -> ObjectVersion:
    remembered = store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint())
    assert remembered is not None

    return remembered.first_seen


def record_sample(store: DynamoStateStore, version: ObjectVersion) -> None:
    store.record_change(replace(change_record(), sample_object=version))


def read_sample(store: DynamoStateStore) -> ObjectVersion:
    found = store.find_change(INVENTORY, "change-1")
    assert found is not None

    return found.sample_object


OBJECT_SITES = [
    pytest.param(
        ObjectSite(
            "firstSeenObject",
            SCHEMA_SORT_KEY,
            SCHEMA_ITEM,
            remember_first_seen,
            read_first_seen,
        ),
        id="remembered-schema",
    ),
    pytest.param(
        ObjectSite(
            "sampleObject", CHANGE_SORT_KEY, CHANGE_ITEM, record_sample, read_sample
        ),
        id="change-record",
    ),
]


@dataclass(frozen=True, slots=True)
class Baseline:
    base_version_id: str | None
    target_fingerprint: str | None
    stored: Mapping[str, str]

    def recorded_on(self, change: ChangeRecord) -> ChangeRecord:
        return replace(
            change,
            base_version_id=self.base_version_id,
            target_fingerprint=self.target_fingerprint,
        )


BASELINES = [
    pytest.param(
        Baseline(
            BASE_VERSION_ID,
            TARGET_FINGERPRINT,
            {"baseVersionId": BASE_VERSION_ID, "targetFingerprint": TARGET_FINGERPRINT},
        ),
        id="base-version-and-target-fingerprint",
    ),
    pytest.param(
        Baseline(BASE_VERSION_ID, None, {"baseVersionId": BASE_VERSION_ID}),
        id="base-version-only",
    ),
    pytest.param(
        Baseline(None, TARGET_FINGERPRINT, {"targetFingerprint": TARGET_FINGERPRINT}),
        id="target-fingerprint-only",
    ),
    pytest.param(Baseline(None, None, {}), id="neither"),
]
EARLIER_THAN_MOMENT = MOMENT - timedelta(minutes=1)
ANOTHER_INSTANTS = [
    pytest.param(minutes_after(1), id="created-later"),
    pytest.param(EARLIER_THAN_MOMENT, id="created-earlier"),
    pytest.param(MOMENT + timedelta(microseconds=1), id="created-a-microsecond-later"),
]
CREATION_INSTANTS = [
    pytest.param(MOMENT, MOMENT_TEXT, id="utc"),
    pytest.param(in_new_york(MOMENT), MOMENT_TEXT, id="another-offset"),
    pytest.param(
        fall_back_local_time(30, repeat=False),
        FIRST_PASS_OF_REPEATED_HOUR_TEXT,
        id="first-pass-of-a-repeated-local-time",
    ),
    pytest.param(
        fall_back_local_time(30, repeat=True),
        SECOND_PASS_OF_REPEATED_HOUR_TEXT,
        id="second-pass-of-a-repeated-local-time",
    ),
]
CHANGE_WRITES = [
    pytest.param(DynamoStateStore.add_change, id="add_change"),
    pytest.param(DynamoStateStore.record_change, id="record_change"),
]
LEGACY_GUARD_ITEM = without(GUARD_ITEM, "createdAt")
STAMPED_CHANGES = [
    pytest.param(PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, STAMP_ITEM, id="all"),
    pytest.param(None, None, None, {}, id="none"),
    pytest.param(
        PROVENANCE, None, None, {"provenance": PROVENANCE_ITEM}, id="provenance-only"
    ),
    pytest.param(
        None,
        BASE_CHANGE_ID,
        None,
        {"baseChangeId": BASE_CHANGE_ID},
        id="base-change-id-only",
    ),
    pytest.param(
        None,
        None,
        BASE_FINGERPRINT,
        {"baseFingerprint": BASE_FINGERPRINT},
        id="base-fingerprint-only",
    ),
    pytest.param(
        PROVENANCE,
        BASE_CHANGE_ID,
        None,
        {"provenance": PROVENANCE_ITEM, "baseChangeId": BASE_CHANGE_ID},
        id="provenance-and-base-change-id",
    ),
    pytest.param(
        PROVENANCE,
        None,
        BASE_FINGERPRINT,
        {"provenance": PROVENANCE_ITEM, "baseFingerprint": BASE_FINGERPRINT},
        id="provenance-and-base-fingerprint",
    ),
    pytest.param(
        None,
        BASE_CHANGE_ID,
        BASE_FINGERPRINT,
        {"baseChangeId": BASE_CHANGE_ID, "baseFingerprint": BASE_FINGERPRINT},
        id="base-change-id-and-base-fingerprint",
    ),
]
CLEARED_STAMPS = [
    pytest.param(
        lambda change: replace(change, provenance=None),
        "provenance",
        id="provenance",
    ),
    pytest.param(
        lambda change: replace(change, base_change_id=None),
        "baseChangeId",
        id="base-change-id",
    ),
    pytest.param(
        lambda change: replace(change, base_fingerprint=None),
        "baseFingerprint",
        id="base-fingerprint",
    ),
]
AWKWARD_STAMP_TEXTS = [
    pytest.param("12345", id="numeric-looking"),
    pytest.param("null", id="null-looking"),
    pytest.param(" padded ", id="padded-with-spaces"),
    pytest.param("tab\tand\nnewline", id="with-a-tab-and-a-newline"),
    pytest.param("CHANGE#2026#change-0", id="looking-like-a-sort-key"),
    pytest.param("cafe\u0301", id="with-a-combining-accent"),
    pytest.param("x" * 2_000, id="long"),
]
STAMPED_CONTENDERS = [
    pytest.param(
        change_stamped(
            PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
        ),
        change_stamped(
            OTHER_PROVENANCE, "change-9", "base-fingerprint-9", ChangeStatus.PROPOSED
        ),
        id="stamped-over-another-stamp",
    ),
    pytest.param(
        change_stamped(None, None, None, ChangeStatus.PROPOSED),
        change_stamped(
            PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
        ),
        id="unstamped-over-stamped",
    ),
    pytest.param(
        change_stamped(
            PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
        ),
        change_stamped(None, None, None, ChangeStatus.PROPOSED),
        id="stamped-over-unstamped",
    ),
]
REJECTED_ADDS = [
    pytest.param(change_record(), id="the-same-change"),
    pytest.param(
        change_record(status=ChangeStatus.APPLYING),
        id="the-same-id-with-another-status",
    ),
    pytest.param(
        change_record(created_at=minutes_after(1)), id="the-same-id-created-later"
    ),
    pytest.param(
        change_record(created_at=EARLIER_THAN_MOMENT), id="the-same-id-created-earlier"
    ),
]
ADDS_AFTER_RECORDING = [
    pytest.param(MOMENT, id="created-at-the-same-instant"),
    pytest.param(minutes_after(1), id="created-later"),
    pytest.param(EARLIER_THAN_MOMENT, id="created-earlier"),
]
CONTENDING_CREATION_STEPS = [
    pytest.param(0, id="the-same-change"),
    pytest.param(1, id="the-same-id-created-at-different-instants"),
]
CONTENDED_CHANGE_IDS = [
    f"contended-change-{number}" for number in range(CONTENDED_ROUNDS)
]
CANCELLED_BY_A_FAILED_CONDITION = [
    pytest.param([CONDITION_FAILED, "None"], id="the-guard-condition-failed"),
    pytest.param(["None", CONDITION_FAILED], id="the-change-condition-failed"),
    pytest.param([CONDITION_FAILED, CONDITION_FAILED], id="both-conditions-failed"),
    pytest.param(
        [CONDITION_FAILED, "TransactionConflict"],
        id="a-failed-condition-beside-a-conflict",
    ),
]
CANCELLED_FOR_ANOTHER_REASON = [
    pytest.param(["None", "TransactionConflict"], id="conflict-with-a-transaction"),
    pytest.param(["ThrottlingError", "None"], id="throttled"),
    pytest.param(["None", "ProvisionedThroughputExceeded"], id="throughput-exceeded"),
    pytest.param(["ValidationError", "None"], id="invalid-item"),
    pytest.param([], id="without-reasons"),
]
CANCELLED_BY_THE_GUARD = [
    pytest.param([CONDITION_FAILED, "None"], id="condition-failed-on-the-first-put"),
    pytest.param(["None", CONDITION_FAILED], id="condition-failed-on-the-second-put"),
]
CONTENDING_RECORDS = [
    pytest.param(0, CONCURRENT_ADDERS, id="the-same-creation-instant"),
    pytest.param(1, 1, id="different-creation-instants"),
]


@pytest.mark.usefixtures("linearizable_moto")
class TestDynamoStateStore(StateStoreContract):
    @pytest.fixture
    def state_store(self, store: DynamoStateStore) -> StateStore:
        return store

    def remembered_schema_record(
        self, state_store: StateStore, ref: TableRef, fingerprint: str
    ) -> RememberedSchema | None:
        remembered = dynamo_store(state_store).remembered_schema_record(
            ref, fingerprint
        )
        if remembered is None:
            return None

        return RememberedSchema(remembered.schema, remembered.first_seen, remembered.at)


class TestDynamoStateStoreSchemaItems:
    @pytest.mark.parametrize("type_text", ROUND_TRIPPED_TYPES)
    def test_a_remembered_schema_is_read_back_with_every_kind_of_column_type(
        self, store: DynamoStateStore, type_text: str
    ) -> None:
        schema = Schema((Column.of("column", type_text, "a described column"),))
        store.remember_schema(INVENTORY, schema, SAMPLE_OBJECT, MOMENT)

        remembered = store.remembered_schema_record(INVENTORY, schema.fingerprint())

        assert remembered is not None
        assert remembered.schema == schema

    def test_the_port_returns_the_remembered_schema_itself(
        self, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        remembered = store.remembered_schema(INVENTORY, SCHEMA.fingerprint())

        assert remembered == SCHEMA

    def test_a_remembered_schema_is_stored_under_its_table_and_fingerprint(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        assert raw_item(table, INVENTORY_PK, SCHEMA_SORT_KEY) == SCHEMA_ITEM

    def test_a_column_comment_is_stored_only_when_the_column_has_one(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, COMMENTED_SCHEMA, SAMPLE_OBJECT, MOMENT)

        item = raw_item(table, INVENTORY_PK, f"SCHEMA#{COMMENTED_SCHEMA.fingerprint()}")

        assert item["columns"] == [
            {"name": "id", "type": "string", "comment": "primary key"},
            {"name": "price", "type": "double"},
        ]

    def test_the_sequencer_of_the_first_object_is_stored_when_it_has_one(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SEQUENCED_SAMPLE_OBJECT, MOMENT)

        item = raw_item(table, INVENTORY_PK, SCHEMA_SORT_KEY)

        assert item["firstSeenObject"] == SEQUENCED_SAMPLE_OBJECT_ITEM

    def test_the_first_observation_is_stored_as_a_utc_timestamp(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, in_new_york(MOMENT))

        item = raw_item(table, INVENTORY_PK, SCHEMA_SORT_KEY)

        assert item["firstSeenAt"] == MOMENT_TEXT

    def test_remembering_a_schema_again_leaves_the_stored_item_untouched(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)
        before = raw_item(table, INVENTORY_PK, SCHEMA_SORT_KEY)

        store.remember_schema(INVENTORY, SCHEMA, LATER_OBJECT, minutes_after(30))

        assert raw_item(table, INVENTORY_PK, SCHEMA_SORT_KEY) == before

    def test_a_remembered_schema_is_returned_with_its_first_observation(
        self, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SEQUENCED_SAMPLE_OBJECT, MOMENT)

        remembered = store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint())

        assert remembered == DynamoRememberedSchema(
            SCHEMA, SEQUENCED_SAMPLE_OBJECT, MOMENT
        )

    def test_a_remembered_schema_is_read_back_as_an_aware_utc_moment(
        self, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, in_new_york(MOMENT))

        remembered = store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint())

        assert remembered is not None
        assert remembered.at.utcoffset() == timedelta(0)


class TestDynamoStateStoreChangeItems:
    @pytest.mark.parametrize("size", SAMPLE_OBJECT_SIZES)
    def test_the_size_of_the_sample_object_is_read_back_exactly(
        self, store: DynamoStateStore, size: int
    ) -> None:
        sample = ObjectVersion(SAMPLE_KEY, size, "etag-1")
        recorded = replace(change_record(), sample_object=sample)
        store.record_change(recorded)

        found = store.find_change(INVENTORY, recorded.id)

        assert found == recorded

    def test_a_change_is_stored_under_its_table_and_creation_instant(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record())

        assert raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY) == CHANGE_ITEM

    @pytest.mark.parametrize(
        ("created_at", "stored_text"),
        [
            pytest.param(MOMENT, MOMENT_TEXT, id="utc"),
            pytest.param(in_new_york(MOMENT), MOMENT_TEXT, id="another-offset"),
            pytest.param(
                MOMENT.replace(microsecond=123456),
                MICROSECOND_MOMENT_TEXT,
                id="microseconds",
            ),
        ],
    )
    def test_the_creation_instant_is_stored_as_fixed_width_utc_text(
        self,
        table: Table,
        store: DynamoStateStore,
        created_at: datetime,
        stored_text: str,
    ) -> None:
        store.record_change(change_record(created_at=created_at))

        item = raw_item(table, INVENTORY_PK, f"CHANGE#{stored_text}#change-1")

        assert item["createdAt"] == stored_text
        assert item["gsi1sk"] == stored_text

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_a_change_is_indexed_by_its_status(
        self, table: Table, store: DynamoStateStore, status: ChangeStatus
    ) -> None:
        store.record_change(change_record(status=status))

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert item["status"] == status.value
        assert item["gsi1pk"] == f"STATUS#{status.value}"

    def test_the_status_index_finds_a_change_by_its_status(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record("change-1", status=ChangeStatus.PROPOSED))
        store.record_change(change_record("change-2", status=ChangeStatus.APPLIED))

        indexed = indexed_items(table, "STATUS#applied")

        assert [item["changeId"] for item in indexed] == ["change-2"]

    def test_recording_a_change_again_moves_it_to_its_new_status_in_the_index(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        applying = change_record(status=ChangeStatus.APPLYING)
        store.record_change(applying)

        store.record_change(applying.with_status(ChangeStatus.APPLIED))

        assert indexed_items(table, "STATUS#applying") == []
        assert len(indexed_items(table, "STATUS#applied")) == 1

    def test_recording_a_change_again_keeps_a_single_item(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        applying = change_record(status=ChangeStatus.APPLYING)
        store.record_change(applying)

        store.record_change(applying.with_status(ChangeStatus.APPLIED))

        assert len(raw_change_items(table)) == 1

    def test_recording_a_change_again_replaces_every_attribute(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with_snapshot = replace(change_record(), previous_snapshot=INLINE_SNAPSHOT)
        store.record_change(with_snapshot)

        store.record_change(change_record())

        assert raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY) == CHANGE_ITEM

    @pytest.mark.parametrize(
        ("schema_change", "stored"),
        [
            pytest.param(
                COLUMN_ADDED,
                {
                    "kind": ChangeKind.COLUMN_ADDED.value,
                    "path": "discount",
                    "observedType": "double",
                },
                id="added-column-has-only-an-observed-type",
            ),
            pytest.param(
                COLUMN_MISSING,
                {
                    "kind": ChangeKind.COLUMN_MISSING.value,
                    "path": "legacy_code",
                    "catalogType": "string",
                },
                id="missing-column-has-only-a-catalog-type",
            ),
            pytest.param(
                TYPE_WIDENED,
                {
                    "kind": ChangeKind.TYPE_WIDENED.value,
                    "path": "quantity",
                    "catalogType": "int",
                    "observedType": "bigint",
                },
                id="widened-type-has-both-types",
            ),
            pytest.param(
                UNTYPED_CHANGE,
                {
                    "kind": ChangeKind.FIELD_CASE_MISMATCH.value,
                    "path": "dimensions.Width",
                },
                id="untyped-change-has-no-types",
            ),
            pytest.param(
                SchemaChange(
                    ChangeKind.TYPE_CONFLICT,
                    "tags",
                    DecimalType(10, 2),
                    ArrayType(PrimitiveType("string")),
                ),
                {
                    "kind": ChangeKind.TYPE_CONFLICT.value,
                    "path": "tags",
                    "catalogType": "decimal(10,2)",
                    "observedType": "array<string>",
                },
                id="nested-types-are-rendered",
            ),
        ],
    )
    def test_a_schema_change_is_stored_with_only_the_types_it_has(
        self,
        table: Table,
        store: DynamoStateStore,
        schema_change: SchemaChange,
        stored: Mapping[str, str],
    ) -> None:
        store.record_change(replace(change_record(), changes=(applied(schema_change),)))

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert item["changes"] == [{**stored, **APPLIED_ACTIONS}]

    def test_a_change_resolved_differently_is_stored_with_what_was_requested_took_effect_and_why(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        downgraded = ResolvedChange(
            TYPE_WIDENED,
            EvolutionAction.PROPOSE,
            EvolutionAction.QUARANTINE,
            READER_UNSAFE_REASON,
        )

        store.record_change(replace(change_record(), changes=(downgraded,)))

        assert stored_entries(table) == [
            {
                "kind": ChangeKind.TYPE_WIDENED.value,
                "path": "quantity",
                "catalogType": "int",
                "observedType": "bigint",
                "requested": "propose",
                "effective": "quarantine",
                "reason": "readerUnsafe:parquet:int->bigint",
            }
        ]

    @pytest.mark.parametrize("action", list(EvolutionAction))
    def test_a_change_kept_as_requested_is_stored_without_a_reason(
        self, table: Table, store: DynamoStateStore, action: EvolutionAction
    ) -> None:
        kept = ResolvedChange(COLUMN_ADDED, action, action)

        store.record_change(replace(change_record(), changes=(kept,)))

        assert stored_entries(table) == [
            {
                "kind": ChangeKind.COLUMN_ADDED.value,
                "path": "discount",
                "observedType": "double",
                "requested": action.value,
                "effective": action.value,
            }
        ]

    def test_schema_changes_are_stored_in_the_order_they_were_found(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        found = (applied(COLUMN_MISSING), applied(COLUMN_ADDED), applied(TYPE_WIDENED))
        store.record_change(replace(change_record(), changes=found))

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        changes = item["changes"]
        assert isinstance(changes, list)
        assert [entry["path"] for entry in changes] == [
            "legacy_code",
            "discount",
            "quantity",
        ]

    def test_a_change_without_schema_changes_stores_an_empty_list(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(replace(change_record(), changes=()))

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert item["changes"] == []

    def test_the_sample_object_sequencer_is_stored_only_when_it_has_one(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(
            replace(change_record(), sample_object=SEQUENCED_SAMPLE_OBJECT)
        )

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert item["sampleObject"] == SEQUENCED_SAMPLE_OBJECT_ITEM

    def test_an_inline_previous_snapshot_is_stored_as_binary_gzip(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(replace(change_record(), previous_snapshot=INLINE_SNAPSHOT))

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert isinstance(item["previousTableInput"], Binary)
        assert stored_bytes(item["previousTableInput"]) == INLINE_SNAPSHOT.compressed
        assert gzip.decompress(stored_bytes(item["previousTableInput"])).decode() == (
            INLINE_SNAPSHOT.snapshot
        )
        assert "previousTableInputUri" not in item

    def test_an_archived_previous_snapshot_is_stored_as_its_uri(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(
            replace(change_record(), previous_snapshot=ARCHIVED_SNAPSHOT)
        )

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert item["previousTableInputUri"] == ARCHIVED_SNAPSHOT.uri
        assert "previousTableInput" not in item

    def test_a_change_without_a_previous_snapshot_stores_neither_attribute(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record())

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)

        assert "previousTableInput" not in item
        assert "previousTableInputUri" not in item

    def test_a_change_is_read_back_with_an_aware_utc_creation_instant(
        self, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record(created_at=in_new_york(MOMENT)))

        found = store.find_change(INVENTORY, "change-1")

        assert found is not None
        assert found.created_at.utcoffset() == timedelta(0)

    @pytest.mark.parametrize("baseline", BASELINES)
    def test_a_change_is_read_back_with_the_base_version_and_target_fingerprint_it_was_recorded_with(
        self, store: DynamoStateStore, baseline: Baseline
    ) -> None:
        recorded = baseline.recorded_on(change_record())
        store.record_change(recorded)

        assert store.find_change(INVENTORY, recorded.id) == recorded
        assert list(store.changes(INVENTORY)) == [recorded]

    @pytest.mark.parametrize("baseline", BASELINES)
    def test_the_base_version_and_target_fingerprint_are_stored_only_when_the_change_has_them(
        self, table: Table, store: DynamoStateStore, baseline: Baseline
    ) -> None:
        store.record_change(baseline.recorded_on(change_record()))

        assert raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY) == {
            **CHANGE_ITEM,
            **baseline.stored,
        }

    def test_a_change_stored_without_a_base_version_or_target_fingerprint_reads_back_with_neither(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, CHANGE_ITEM)

        found = store.find_change(INVENTORY, "change-1")

        assert found is not None
        assert (found.base_version_id, found.target_fingerprint) == (None, None)


class TestDynamoStateStoreAddedChangeItems:
    @pytest.mark.parametrize("change", CHANGE_VARIANTS)
    def test_an_added_change_is_stored_as_record_change_stores_it(
        self, table: Table, store: DynamoStateStore, change: ChangeRecord
    ) -> None:
        store.add_change(change)
        added = raw_items(table, INVENTORY_PK)

        store.record_change(change)

        assert raw_items(table, INVENTORY_PK) == added

    @pytest.mark.parametrize(
        ("ref", "partition_key"),
        [
            pytest.param(INVENTORY, INVENTORY_PK, id="inventory"),
            pytest.param(RATES, RATES_PK, id="rates"),
        ],
    )
    def test_an_added_change_stores_a_guard_holding_its_id_and_creation_instant_in_its_table(
        self, table: Table, store: DynamoStateStore, ref: TableRef, partition_key: str
    ) -> None:
        store.add_change(change_record("change-1", ref))

        assert raw_item(table, partition_key, GUARD_SORT_KEY) == {
            "pk": partition_key,
            "sk": GUARD_SORT_KEY,
            "changeId": "change-1",
            "createdAt": MOMENT_TEXT,
        }

    @pytest.mark.parametrize("rejected", REJECTED_ADDS)
    def test_a_rejected_add_leaves_every_stored_item_unchanged(
        self, table: Table, store: DynamoStateStore, rejected: ChangeRecord
    ) -> None:
        store.add_change(change_record())
        before = raw_items(table, INVENTORY_PK)

        was_added = store.add_change(rejected)

        assert was_added is False
        assert raw_items(table, INVENTORY_PK) == before

    @pytest.mark.parametrize("created_at", ADDS_AFTER_RECORDING)
    def test_an_add_after_record_change_leaves_every_stored_item_unchanged(
        self, table: Table, store: DynamoStateStore, created_at: datetime
    ) -> None:
        store.record_change(change_record(status=ChangeStatus.APPLYING))
        before = raw_items(table, INVENTORY_PK)

        was_added = store.add_change(
            change_record(status=ChangeStatus.PROPOSED, created_at=created_at)
        )

        assert was_added is False
        assert raw_items(table, INVENTORY_PK) == before

    def test_an_added_change_is_indexed_by_its_status_but_its_guard_is_not(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.add_change(change_record())

        assert indexed_count(table) == 1


class TestDynamoStateStoreChangeGuards:
    def test_recording_a_change_stores_a_guard_holding_its_id_and_creation_instant(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record())

        assert raw_item(table, INVENTORY_PK, GUARD_SORT_KEY) == GUARD_ITEM

    @pytest.mark.parametrize("write", CHANGE_WRITES)
    @pytest.mark.parametrize(("created_at", "created_at_text"), CREATION_INSTANTS)
    def test_a_change_is_keyed_and_guarded_by_the_utc_text_of_its_creation_instant(
        self,
        table: Table,
        store: DynamoStateStore,
        write: Callable[[DynamoStateStore, ChangeRecord], object],
        created_at: datetime,
        created_at_text: str,
    ) -> None:
        write(store, change_record(created_at=created_at))

        [stored] = raw_change_items(table)
        assert stored["sk"] == f"{CHANGE_SORT_PREFIX}{created_at_text}#change-1"
        assert stored["createdAt"] == created_at_text
        assert (
            raw_item(table, INVENTORY_PK, GUARD_SORT_KEY)["createdAt"]
            == created_at_text
        )

    def test_recording_a_change_again_in_another_offset_keeps_its_row_and_its_guard(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        stored = change_record(status=ChangeStatus.APPLYING)
        store.record_change(stored)

        store.record_change(
            replace(stored, status=ChangeStatus.APPLIED, created_at=in_new_york(MOMENT))
        )

        [row] = raw_change_items(table)
        assert (row["sk"], row["status"]) == (CHANGE_SORT_KEY, "applied")
        assert raw_guard_items(table) == [GUARD_ITEM]

    @pytest.mark.parametrize("created_at", ANOTHER_INSTANTS)
    @pytest.mark.parametrize("write", CHANGE_WRITES)
    def test_a_refused_record_leaves_every_stored_item_unchanged(
        self,
        table: Table,
        store: DynamoStateStore,
        write: Callable[[DynamoStateStore, ChangeRecord], object],
        created_at: datetime,
    ) -> None:
        write(store, change_record(status=ChangeStatus.APPLYING))
        before = raw_items(table, INVENTORY_PK)

        with pytest.raises(StateError):
            store.record_change(
                change_record(status=ChangeStatus.APPLIED, created_at=created_at)
            )

        assert raw_items(table, INVENTORY_PK) == before

    def test_a_refused_record_names_the_change(self, store: DynamoStateStore) -> None:
        store.record_change(change_record("refused-change"))

        message = message_of_failure(
            lambda: store.record_change(
                change_record("refused-change", created_at=minutes_after(5))
            )
        )

        assert "refused-change" in message

    def test_a_record_with_another_creation_time_is_refused_beside_a_guard_without_one(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, CHANGE_ITEM)
        put_raw(table, LEGACY_GUARD_ITEM)
        before = raw_items(table, INVENTORY_PK)

        with pytest.raises(StateError):
            store.record_change(
                change_record(status=ChangeStatus.APPLIED, created_at=minutes_after(5))
            )

        assert raw_items(table, INVENTORY_PK) == before

    def test_an_add_is_refused_beside_a_guard_without_a_creation_time(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, LEGACY_GUARD_ITEM)

        was_added = store.add_change(change_record(status=ChangeStatus.APPLYING))

        assert was_added is False
        assert raw_items(table, INVENTORY_PK) == [LEGACY_GUARD_ITEM]

    def test_recording_a_change_again_keeps_a_single_guard(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        applying = change_record(status=ChangeStatus.APPLYING)
        store.record_change(applying)

        store.record_change(applying.with_status(ChangeStatus.APPLIED))

        assert raw_guard_items(table) == [GUARD_ITEM]

    @pytest.mark.parametrize("status", LISTING_STATUSES)
    def test_a_guard_without_a_change_is_not_listed(
        self, table: Table, store: DynamoStateStore, status: ChangeStatus | None
    ) -> None:
        put_raw(table, GUARD_ITEM)

        assert list(store.changes(INVENTORY, status)) == []

    def test_a_guard_without_a_change_is_not_found_as_a_change(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, GUARD_ITEM)

        assert store.find_change(INVENTORY, "change-1") is None


class TestDynamoStateStoreChangeTransactions:
    def test_adding_a_change_is_one_transaction_and_reads_nothing_before_it(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})

            store.add_change(change_record())

            stubber.assert_no_pending_responses()
        assert [request.operation for request in wire_requests] == [
            TRANSACT_WRITE_ITEMS
        ]

    def test_adding_a_change_puts_the_change_and_its_guard_each_only_if_absent(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})

            store.add_change(change_record())

        puts = puts_of_the_only_transaction(wire_requests)
        assert [put.table_name for put in puts] == [TABLE_NAME] * 2
        assert [put.condition for put in puts] == [ITEM_IS_ABSENT] * 2
        assert written_items(puts) == wired_items(CHANGE_ITEM, GUARD_ITEM)

    def test_recording_a_change_is_one_transaction_and_reads_nothing_before_it(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})

            store.record_change(change_record())

            stubber.assert_no_pending_responses()
        assert [request.operation for request in wire_requests] == [
            TRANSACT_WRITE_ITEMS
        ]

    def test_recording_a_change_puts_the_change_unconditionally_and_its_guard_if_absent_or_of_the_same_instant(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})

            store.record_change(change_record())

        puts = puts_of_the_only_transaction(wire_requests)
        assert [put.table_name for put in puts] == [TABLE_NAME] * 2
        assert written_items(puts) == wired_items(CHANGE_ITEM, GUARD_ITEM)
        assert put_with_sort_key(puts, CHANGE_SORT_KEY).condition is None
        assert alternatives_of(put_with_sort_key(puts, GUARD_SORT_KEY).condition) == {
            ITEM_IS_ABSENT,
            f"createdAt = {MOMENT_TEXT}",
        }

    @pytest.mark.parametrize(("created_at", "created_at_text"), CREATION_INSTANTS)
    def test_the_guard_of_a_recorded_change_is_conditioned_on_the_utc_text_of_its_creation_instant(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
        created_at: datetime,
        created_at_text: str,
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})

            store.record_change(change_record(created_at=created_at))

        puts = puts_of_the_only_transaction(wire_requests)
        guard = put_with_sort_key(puts, GUARD_SORT_KEY)
        assert guard.item["createdAt"] == {"S": created_at_text}
        assert alternatives_of(guard.condition) == {
            ITEM_IS_ABSENT,
            f"createdAt = {created_at_text}",
        }

    @pytest.mark.parametrize("reason_codes", CANCELLED_BY_THE_GUARD)
    def test_a_record_cancelled_by_a_failed_condition_raises_a_state_error_naming_the_change(
        self, table: Table, store: DynamoStateStore, reason_codes: list[str]
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            cancel_transaction(stubber, reason_codes)

            message = message_of_failure(
                lambda: store.record_change(change_record("refused-change"))
            )

        assert "refused-change" in message

    def test_a_record_refused_by_its_guard_chains_the_cancelled_transaction(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            cancel_transaction(stubber, [CONDITION_FAILED, "None"])

            with pytest.raises(StateError) as raised:
                store.record_change(change_record())

        cause = raised.value.__cause__
        assert isinstance(cause, ClientError)
        assert cause.response["Error"]["Code"] == TRANSACTION_CANCELED

    @pytest.mark.parametrize("reason_codes", CANCELLED_FOR_ANOTHER_REASON)
    def test_a_record_cancelled_for_another_reason_is_not_swallowed(
        self, table: Table, store: DynamoStateStore, reason_codes: list[str]
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            cancel_transaction(stubber, reason_codes)

            with pytest.raises(ClientError) as raised:
                store.record_change(change_record())

        assert raised.value.response["Error"]["Code"] == TRANSACTION_CANCELED

    def test_a_validation_failure_of_a_recorded_transaction_is_not_swallowed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error("transact_write_items", VALIDATION_FAILURE)

            with pytest.raises(ClientError) as raised:
                store.record_change(change_record())

        assert raised.value.response["Error"]["Code"] == VALIDATION_FAILURE

    @pytest.mark.parametrize("reason_codes", CANCELLED_BY_A_FAILED_CONDITION)
    def test_a_transaction_cancelled_by_a_failed_condition_reports_no_change_added(
        self, table: Table, store: DynamoStateStore, reason_codes: list[str]
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            cancel_transaction(stubber, reason_codes)

            was_added = store.add_change(change_record())

        assert was_added is False

    @pytest.mark.parametrize("reason_codes", CANCELLED_FOR_ANOTHER_REASON)
    def test_a_transaction_cancelled_for_another_reason_is_not_swallowed(
        self, table: Table, store: DynamoStateStore, reason_codes: list[str]
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            cancel_transaction(stubber, reason_codes)

            with pytest.raises(ClientError) as raised:
                store.add_change(change_record())

        assert raised.value.response["Error"]["Code"] == TRANSACTION_CANCELED

    def test_a_validation_failure_of_the_transaction_is_not_swallowed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error("transact_write_items", VALIDATION_FAILURE)

            with pytest.raises(ClientError) as raised:
                store.add_change(change_record())

        assert raised.value.response["Error"]["Code"] == VALIDATION_FAILURE


class TestDynamoStateStoreStampedChanges:
    @pytest.mark.parametrize("write", CHANGE_WRITES)
    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint", "stamps"), STAMPED_CHANGES
    )
    def test_a_change_is_stored_with_exactly_the_stamps_it_carries(
        self,
        table: Table,
        store: DynamoStateStore,
        write: Callable[[DynamoStateStore, ChangeRecord], object],
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
        stamps: StoredItem,
    ) -> None:
        change = change_stamped(
            provenance, base_change_id, base_fingerprint, ChangeStatus.PROPOSED
        )

        write(store, change)

        assert raw_change_items(table) == [{**CHANGE_ITEM, **stamps}]

    @pytest.mark.parametrize("write", CHANGE_WRITES)
    @pytest.mark.parametrize("provenance", PROVENANCE_VARIANTS)
    def test_every_kind_of_provenance_is_stored_as_a_map_of_its_three_values(
        self,
        table: Table,
        store: DynamoStateStore,
        write: Callable[[DynamoStateStore, ChangeRecord], object],
        provenance: Provenance,
    ) -> None:
        write(store, change_stamped(provenance, None, None, ChangeStatus.PROPOSED))

        [stored] = raw_change_items(table)
        assert stored["provenance"] == {
            "mode": provenance.mode.value,
            "origin": provenance.origin.value,
            "correlationId": provenance.correlation_id,
        }

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint", "stamps"), STAMPED_CHANGES
    )
    def test_stamps_stored_in_a_change_item_are_decoded_into_the_change(
        self,
        table: Table,
        store: DynamoStateStore,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
        stamps: StoredItem,
    ) -> None:
        put_raw(table, {**CHANGE_ITEM, **stamps})
        decoded = change_stamped(
            provenance, base_change_id, base_fingerprint, ChangeStatus.PROPOSED
        )

        assert store.find_change(INVENTORY, "change-1") == decoded
        assert list(store.changes(INVENTORY)) == [decoded]
        assert list(store.changes(INVENTORY, ChangeStatus.PROPOSED)) == [decoded]

    @pytest.mark.parametrize(("cleared", "attribute"), CLEARED_STAMPS)
    def test_recording_a_change_again_without_a_stamp_leaves_no_stale_attribute(
        self,
        table: Table,
        store: DynamoStateStore,
        cleared: Callable[[ChangeRecord], ChangeRecord],
        attribute: str,
    ) -> None:
        stamped = change_stamped(
            PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
        )
        store.record_change(stamped)

        store.record_change(cleared(stamped))

        assert raw_change_items(table) == [
            without({**CHANGE_ITEM, **STAMP_ITEM}, attribute)
        ]

    @pytest.mark.parametrize("write", CHANGE_WRITES)
    def test_the_guard_of_a_stamped_change_carries_none_of_its_stamps(
        self,
        table: Table,
        store: DynamoStateStore,
        write: Callable[[DynamoStateStore, ChangeRecord], object],
    ) -> None:
        write(
            store,
            change_stamped(
                PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
            ),
        )

        assert raw_guard_items(table) == [GUARD_ITEM]

    @pytest.mark.parametrize("write", CHANGE_WRITES)
    def test_the_stamps_ride_in_the_one_transaction_that_writes_the_change_and_its_guard(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
        write: Callable[[DynamoStateStore, ChangeRecord], object],
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})

            write(
                store,
                change_stamped(
                    PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
                ),
            )

            stubber.assert_no_pending_responses()
        puts = puts_of_the_only_transaction(wire_requests)
        assert written_items(puts) == wired_items(
            {**CHANGE_ITEM, **STAMP_ITEM}, GUARD_ITEM
        )

    @pytest.mark.parametrize("write", CHANGE_WRITES)
    @pytest.mark.parametrize("text", AWKWARD_STAMP_TEXTS)
    def test_stamp_texts_are_stored_and_read_back_exactly_as_given(
        self,
        table: Table,
        store: DynamoStateStore,
        write: Callable[[DynamoStateStore, ChangeRecord], object],
        text: str,
    ) -> None:
        change = change_stamped(
            replace(OTHER_PROVENANCE, correlation_id=text),
            text,
            text,
            ChangeStatus.PROPOSED,
        )

        write(store, change)

        [stored] = raw_change_items(table)
        assert stored["provenance"] == {
            "mode": "shadow",
            "origin": "reconcile",
            "correlationId": text,
        }
        assert stored["baseChangeId"] == text
        assert stored["baseFingerprint"] == text
        assert store.find_change(INVENTORY, "change-1") == change

    def test_an_unknown_key_in_the_stored_provenance_is_ignored(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(
            table,
            {
                **CHANGE_ITEM,
                "provenance": {**PROVENANCE_ITEM, "recordedBy": "a-newer-writer"},
            },
        )

        found = store.find_change(INVENTORY, "change-1")

        assert found == change_stamped(PROVENANCE, None, None, ChangeStatus.PROPOSED)

    @pytest.mark.parametrize("write", CHANGE_WRITES)
    def test_stamps_leave_the_conditions_of_the_transaction_as_they_are(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
        write: Callable[[DynamoStateStore, ChangeRecord], object],
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("transact_write_items", {})
            stubber.add_response("transact_write_items", {})

            write(store, change_stamped(None, None, None, ChangeStatus.PROPOSED))
            write(
                store,
                change_stamped(
                    PROVENANCE, BASE_CHANGE_ID, BASE_FINGERPRINT, ChangeStatus.PROPOSED
                ),
            )

        unstamped = puts_of_the_only_transaction(wire_requests[:1])
        stamped = puts_of_the_only_transaction(wire_requests[1:])
        assert [put.condition for put in stamped] == [
            put.condition for put in unstamped
        ]

    @pytest.mark.parametrize("first_write", CHANGE_WRITES)
    @pytest.mark.parametrize(("winner", "loser"), STAMPED_CONTENDERS)
    def test_an_add_that_loses_leaves_the_stamps_of_the_stored_change_untouched(
        self,
        table: Table,
        store: DynamoStateStore,
        first_write: Callable[[DynamoStateStore, ChangeRecord], object],
        winner: ChangeRecord,
        loser: ChangeRecord,
    ) -> None:
        first_write(store, winner)
        stored = raw_items(table, INVENTORY_PK)

        was_added = store.add_change(loser)

        assert was_added is False
        assert raw_items(table, INVENTORY_PK) == stored


@pytest.mark.usefixtures("linearizable_moto")
class TestDynamoStateStoreConcurrentAdds:
    @pytest.mark.usefixtures("frequent_thread_switches")
    @pytest.mark.parametrize("minutes_apart", CONTENDING_CREATION_STEPS)
    def test_of_many_concurrent_adds_of_the_same_id_exactly_one_wins_and_is_stored(
        self, table: Table, store: DynamoStateStore, minutes_apart: int
    ) -> None:
        with ThreadPoolExecutor(max_workers=CONCURRENT_ADDERS) as executor:
            races = [
                race_to_add_all(
                    store, executor, contending_adds(change_id, minutes_apart)
                )
                for change_id in CONTENDED_CHANGE_IDS
            ]

        assert [sum(add.was_added for add in race) for race in races] == [1] * len(
            CONTENDED_CHANGE_IDS
        )
        assert [
            store.find_change(INVENTORY, change_id)
            for change_id in CONTENDED_CHANGE_IDS
        ] == [winning_change_of(race) for race in races]
        assert len(raw_change_items(table)) == len(CONTENDED_CHANGE_IDS)
        assert len(raw_guard_items(table)) == len(CONTENDED_CHANGE_IDS)


@pytest.mark.usefixtures("linearizable_moto")
class TestDynamoStateStoreConcurrentRecords:
    @pytest.mark.usefixtures("frequent_thread_switches")
    @pytest.mark.parametrize(("minutes_apart", "stored_count"), CONTENDING_RECORDS)
    def test_of_many_concurrent_records_of_the_same_id_only_those_of_one_creation_instant_are_stored(
        self,
        table: Table,
        store: DynamoStateStore,
        minutes_apart: int,
        stored_count: int,
    ) -> None:
        with ThreadPoolExecutor(max_workers=CONCURRENT_ADDERS) as executor:
            races = [
                race_to_write_all(
                    store,
                    executor,
                    contending_adds(change_id, minutes_apart),
                    [was_recorded],
                )
                for change_id in CONTENDED_CHANGE_IDS
            ]

        assert [sum(record.was_stored for record in race) for race in races] == [
            stored_count
        ] * len(CONTENDED_CHANGE_IDS)
        assert len(raw_change_items(table)) == len(CONTENDED_CHANGE_IDS)
        assert len(raw_guard_items(table)) == len(CONTENDED_CHANGE_IDS)
        for change_id, race in zip(CONTENDED_CHANGE_IDS, races, strict=True):
            stored = store.find_change(INVENTORY, change_id)
            assert stored in [record.change for record in race if record.was_stored]

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_of_concurrent_adds_and_records_of_the_same_id_created_at_different_instants_exactly_one_is_stored(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with ThreadPoolExecutor(max_workers=CONCURRENT_ADDERS) as executor:
            races = [
                race_to_write_all(
                    store,
                    executor,
                    contending_adds(change_id, minutes_apart=1),
                    [DynamoStateStore.add_change, was_recorded],
                )
                for change_id in CONTENDED_CHANGE_IDS
            ]

        assert [sum(write.was_stored for write in race) for race in races] == [1] * len(
            CONTENDED_CHANGE_IDS
        )
        assert len(raw_change_items(table)) == len(CONTENDED_CHANGE_IDS)
        assert len(raw_guard_items(table)) == len(CONTENDED_CHANGE_IDS)
        for change_id, race in zip(CONTENDED_CHANGE_IDS, races, strict=True):
            assert store.find_change(INVENTORY, change_id) == next(
                write.change for write in race if write.was_stored
            )


class TestDynamoStateStoreReentrantRequests:
    @pytest.fixture(autouse=True)
    def other_requests_during_every_build(
        self,
        table: Table,
        store: DynamoStateStore,
        interrupt_expression_builds: Callable[[Callable[[], object]], None],
    ) -> None:
        def other_requests() -> None:
            list(store.changes(RATES, ChangeStatus.APPLIED))
            store.find_change(RATES, "other-change")
            list(store.partitions_with_status(RATES, PartitionStatus.REGISTERED))
            table.meta.client.describe_table(TableName=TABLE_NAME)

        interrupt_expression_builds(other_requests)

    def test_changes_are_listed_while_other_requests_are_made_building_the_query(
        self, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record("first"))
        store.record_change(change_record("second", status=ChangeStatus.APPLIED))
        store.record_change(change_record("rates-change", ref=RATES))

        assert sorted(change_ids(store.changes(INVENTORY))) == ["first", "second"]

    def test_changes_of_a_status_are_listed_while_other_requests_are_made_building_the_query(
        self, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record("proposed"))
        store.record_change(change_record("applied", status=ChangeStatus.APPLIED))
        store.record_change(
            change_record("rates-applied", ref=RATES, status=ChangeStatus.APPLIED)
        )

        listed = store.changes(INVENTORY, ChangeStatus.APPLIED)

        assert change_ids(listed) == ["applied"]

    def test_a_change_is_found_while_other_requests_are_made_building_the_query(
        self, store: DynamoStateStore
    ) -> None:
        wanted = change_record("wanted")
        store.record_change(wanted)
        store.record_change(change_record("unwanted"))

        assert store.find_change(INVENTORY, "wanted") == wanted

    def test_an_unknown_change_is_not_found_while_other_requests_are_made_building_the_query(
        self, store: DynamoStateStore
    ) -> None:
        store.record_change(change_record("known"))

        assert store.find_change(INVENTORY, "unknown") is None

    def test_partitions_of_a_status_are_listed_while_other_requests_are_made_building_the_query(
        self, store: DynamoStateStore
    ) -> None:
        store.save_partition(partition_in(PartitionStatus.REGISTERED, OCTOBER))
        store.save_partition(partition_in(PartitionStatus.EMPTY_CANDIDATE, NOVEMBER))
        store.save_partition(partition_in(PartitionStatus.REGISTERED, OCTOBER, RATES))

        listed = store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)

        assert [state.partition.values for state in listed] == [OCTOBER]

    def test_a_change_is_added_once_while_other_requests_are_made_building_the_request(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        first = change_record("added")
        again = change_record("added", status=ChangeStatus.APPLIED)

        assert store.add_change(first) is True
        assert store.add_change(again) is False

        stored = raw_item(
            table, INVENTORY_PK, f"{CHANGE_SORT_PREFIX}{MOMENT_TEXT}#added"
        )
        assert stored["status"] == ChangeStatus.PROPOSED.value

    def test_a_schema_is_remembered_once_while_other_requests_are_made_building_the_request(
        self, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        store.remember_schema(INVENTORY, SCHEMA, LATER_OBJECT, minutes_after(30))

        remembered = store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint())
        assert remembered is not None
        assert remembered.first_seen == SAMPLE_OBJECT
        assert remembered.at == MOMENT


class TestDynamoStateStoreSupersededChanges:
    def test_a_change_superseded_while_applying_is_read_back_superseded_with_its_baseline(
        self, store: DynamoStateStore
    ) -> None:
        applying = baselined()
        store.record_change(applying)
        superseded = applying.with_status(ChangeStatus.SUPERSEDED)

        store.record_change(superseded)

        assert store.find_change(INVENTORY, applying.id) == superseded

    def test_a_superseded_change_moves_from_the_applying_entry_to_the_superseded_entry_of_the_status_index(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        applying = baselined()
        store.record_change(applying)

        store.record_change(applying.with_status(ChangeStatus.SUPERSEDED))

        item = raw_item(table, INVENTORY_PK, CHANGE_SORT_KEY)
        assert item["status"] == "superseded"
        assert item["gsi1pk"] == "STATUS#superseded"
        assert item["gsi1sk"] == MOMENT_TEXT
        assert indexed_items(table, "STATUS#applying") == []
        assert [
            entry["changeId"] for entry in indexed_items(table, "STATUS#superseded")
        ] == ["change-1"]

    @pytest.mark.parametrize(
        ("status", "expected_ids"),
        [
            pytest.param(ChangeStatus.SUPERSEDED, ["change-2"], id="superseded"),
            pytest.param(ChangeStatus.APPLYING, ["change-1"], id="applying"),
        ],
    )
    def test_changes_are_listed_by_their_applying_or_superseded_status(
        self,
        store: DynamoStateStore,
        status: ChangeStatus,
        expected_ids: list[str],
    ) -> None:
        store.record_change(baselined("change-1", ChangeStatus.APPLYING))
        store.record_change(baselined("change-2", ChangeStatus.SUPERSEDED))

        assert change_ids(store.changes(INVENTORY, status)) == expected_ids


class TestDynamoStateStorePartitionItems:
    def test_a_partition_is_stored_under_its_table_and_joined_values(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.save_partition(registered_partition())

        assert raw_item(table, PARTITIONS_PK, OCTOBER_SORT_KEY) == PARTITION_ITEM

    def test_the_values_of_a_partition_are_joined_with_slashes(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        daily = replace(
            registered_partition(),
            partition=PartitionRef(
                INVENTORY, ("year", "month", "day"), ("2026", "10", "01")
            ),
        )
        store.save_partition(daily)

        item = raw_item(table, PARTITIONS_PK, "2026/10/01")

        assert item["partitionKeys"] == ["year", "month", "day"]

    def test_an_empty_candidate_partition_stores_since_when_it_was_empty(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.save_partition(partition_in(PartitionStatus.EMPTY_CANDIDATE))

        item = raw_item(table, PARTITIONS_PK, OCTOBER_SORT_KEY)

        assert item["status"] == "empty_candidate"
        assert item["emptySince"] == FIVE_MINUTES_LATER_TEXT
        assert item["updatedAt"] == FIVE_MINUTES_LATER_TEXT

    @pytest.mark.parametrize(
        "status",
        [
            PartitionStatus.REGISTERED,
            PartitionStatus.QUARANTINED,
            PartitionStatus.REMOVED,
        ],
    )
    def test_a_partition_that_is_not_an_empty_candidate_stores_no_empty_since(
        self, table: Table, store: DynamoStateStore, status: PartitionStatus
    ) -> None:
        store.save_partition(partition_in(status))

        item = raw_item(table, PARTITIONS_PK, OCTOBER_SORT_KEY)

        assert item["status"] == status.value
        assert "emptySince" not in item

    def test_a_partition_stores_its_timestamps_as_utc_text(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        empty_candidate = replace(
            partition_in(PartitionStatus.EMPTY_CANDIDATE),
            empty_since=in_new_york(minutes_after(5)),
            updated_at=in_new_york(minutes_after(6)),
        )
        store.save_partition(empty_candidate)

        item = raw_item(table, PARTITIONS_PK, OCTOBER_SORT_KEY)

        assert item["emptySince"] == FIVE_MINUTES_LATER_TEXT
        assert item["updatedAt"] == SIX_MINUTES_LATER_TEXT

    def test_a_partition_is_not_in_the_status_index(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.save_partition(registered_partition())

        assert indexed_count(table) == 0

    def test_a_partition_is_read_back_with_aware_utc_moments(
        self, store: DynamoStateStore
    ) -> None:
        empty_candidate = replace(
            partition_in(PartitionStatus.EMPTY_CANDIDATE),
            empty_since=in_new_york(minutes_after(5)),
            updated_at=in_new_york(minutes_after(6)),
        )
        store.save_partition(empty_candidate)

        found = store.find_partition(INVENTORY, OCTOBER)

        assert found is not None
        assert found.updated_at.utcoffset() == timedelta(0)
        assert found.empty_since is not None
        assert found.empty_since.utcoffset() == timedelta(0)


class TestDynamoStateStoreStatusIndex:
    def test_only_changes_are_in_the_status_index(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)
        store.save_partition(registered_partition())

        store.record_change(change_record())

        assert indexed_count(table) == 1


STORED_RUN_SUMMARIES = [
    pytest.param(RUN_SUMMARY, {}, id="without-optional-attributes"),
    pytest.param(
        replace(RUN_SUMMARY, outcomes=RUN_OUTCOMES),
        {"outcomes": RUN_OUTCOMES},
        id="outcomes",
    ),
    pytest.param(replace(RUN_SUMMARY, applied=False), {"applied": False}, id="dry-run"),
    pytest.param(
        replace(RUN_SUMMARY, error=RUN_ERROR), {"error": RUN_ERROR}, id="error"
    ),
    pytest.param(
        replace(RUN_SUMMARY, cause=RUN_CAUSE), {"cause": RUN_CAUSE}, id="cause"
    ),
    pytest.param(
        replace(
            RUN_SUMMARY,
            status="failed",
            succeeded=0,
            failed=2,
            outcomes=RUN_OUTCOMES,
            error=RUN_ERROR,
            cause=RUN_CAUSE,
        ),
        {
            "status": "failed",
            "succeeded": 0,
            "failed": 2,
            "outcomes": RUN_OUTCOMES,
            "error": RUN_ERROR,
            "cause": RUN_CAUSE,
        },
        id="failure",
    ),
]


class TestDynamoStateStoreRunItems:
    def test_a_run_is_stored_under_its_id_and_the_summary_sort_key(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_run(run_record())

        assert raw_item(table, RUN_PK, RUN_SORT_KEY) == RUN_ITEM

    @pytest.mark.parametrize(("summary", "stored"), STORED_RUN_SUMMARIES)
    def test_the_summary_of_a_run_is_stored_with_only_the_attributes_it_has(
        self,
        table: Table,
        store: DynamoStateStore,
        summary: RunSummary,
        stored: Mapping[str, object],
    ) -> None:
        store.record_run(run_record(summary=summary))

        item = raw_item(table, RUN_PK, RUN_SORT_KEY)

        assert item["summary"] == {**RUN_SUMMARY_ITEM, **stored}

    def test_the_table_of_a_run_is_stored_in_its_qualified_form(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_run(run_record(ref=RATES))

        item = raw_item(table, RUN_PK, RUN_SORT_KEY)

        assert item["table"] == "example_db.rates"

    @pytest.mark.parametrize(
        ("started_at", "finished_at", "started_text", "finished_text"),
        [
            pytest.param(
                MOMENT,
                minutes_after(7),
                MOMENT_TEXT,
                SEVEN_MINUTES_LATER_TEXT,
                id="utc",
            ),
            pytest.param(
                in_new_york(MOMENT),
                in_new_york(minutes_after(7)),
                MOMENT_TEXT,
                SEVEN_MINUTES_LATER_TEXT,
                id="another-offset",
            ),
            pytest.param(
                MOMENT.replace(microsecond=123456),
                minutes_after(7).replace(microsecond=654321),
                MICROSECOND_MOMENT_TEXT,
                "2026-01-15T12:07:00.654321Z",
                id="microseconds",
            ),
        ],
    )
    def test_the_instants_of_a_run_are_stored_as_fixed_width_utc_text(
        self,
        table: Table,
        store: DynamoStateStore,
        started_at: datetime,
        finished_at: datetime,
        started_text: str,
        finished_text: str,
    ) -> None:
        store.record_run(run_record(started_at=started_at, finished_at=finished_at))

        item = raw_item(table, RUN_PK, RUN_SORT_KEY)

        assert item["startedAt"] == started_text
        assert item["finishedAt"] == finished_text

    def test_a_run_is_not_indexed_by_status_and_does_not_expire(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_run(run_record())

        item = raw_item(table, RUN_PK, RUN_SORT_KEY)

        assert indexed_count(table) == 0
        assert not {"gsi1pk", "gsi1sk", "expiresAt"} & set(item)

    def test_recording_a_run_writes_only_the_run_item(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_run(run_record())

        assert scanned_items(table) == [RUN_ITEM]

    def test_recording_a_run_again_replaces_the_whole_item(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.record_run(
            run_record(
                summary=replace(
                    RUN_SUMMARY,
                    outcomes=RUN_OUTCOMES,
                    error=RUN_ERROR,
                    cause=RUN_CAUSE,
                )
            )
        )

        store.record_run(run_record())

        assert scanned_items(table) == [RUN_ITEM]

    def test_recording_a_run_leaves_every_other_item_of_the_table_untouched(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)
        store.record_change(change_record())
        store.save_partition(registered_partition())
        before = scanned_items(table)

        store.record_run(run_record())

        after = scanned_items(table)
        assert [item for item in after if item["pk"] != RUN_PK] == before
        assert len(after) == len(before) + 1

    def test_a_recorded_run_is_not_a_remembered_schema(
        self, store: DynamoStateStore
    ) -> None:
        store.record_run(run_record(SCHEMA.fingerprint()))

        assert store.remembered_schema(INVENTORY, SCHEMA.fingerprint()) is None
        assert store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint()) is None

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_a_recorded_run_is_not_listed_among_the_changes_of_any_status(
        self, store: DynamoStateStore, status: ChangeStatus
    ) -> None:
        store.record_run(run_record())

        assert list(store.changes(INVENTORY, status)) == []


UNDECODABLE_PARTITIONS = [
    pytest.param({**PARTITION_ITEM, "status": "vanished"}, id="unknown-status"),
    pytest.param(without(PARTITION_ITEM, "location"), id="missing-location"),
    pytest.param(
        {**PARTITION_ITEM, "updatedAt": UNREADABLE_TEXT}, id="unreadable-timestamp"
    ),
    pytest.param(
        {**PARTITION_ITEM, "status": "empty_candidate"},
        id="empty-candidate-without-empty-since",
    ),
    pytest.param(
        {**PARTITION_ITEM, "partitionKeys": ["year"]}, id="fewer-keys-than-values"
    ),
    pytest.param(
        {**PARTITION_ITEM, "emptySince": MOMENT_TEXT},
        id="empty-since-on-a-registered-partition",
    ),
]
UNDECODABLE_CHANGES = [
    pytest.param({**CHANGE_ITEM, "status": "vanished"}, id="unknown-status"),
    pytest.param(
        {
            **CHANGE_ITEM,
            "changes": [{"kind": "vanished", "path": "discount"}],
        },
        id="unknown-change-kind",
    ),
    pytest.param(
        {
            **CHANGE_ITEM,
            "changes": [
                {
                    "kind": ChangeKind.COLUMN_ADDED.value,
                    "path": "discount",
                    "observedType": NOT_A_HIVE_TYPE,
                }
            ],
        },
        id="unparseable-type",
    ),
    pytest.param(without(CHANGE_ITEM, "sampleObject"), id="missing-sample-object"),
    pytest.param(
        {**CHANGE_ITEM, "createdAt": UNREADABLE_TEXT}, id="unreadable-timestamp"
    ),
    pytest.param(
        {**CHANGE_ITEM, "previousTableInput": Binary(NOT_GZIP)},
        id="previous-snapshot-that-is-not-gzip",
    ),
    pytest.param(
        {**CHANGE_ITEM, "previousTableInputUri": NOT_AN_S3_URI},
        id="previous-snapshot-uri-that-is-not-an-s3-uri",
    ),
    pytest.param(
        {**CHANGE_ITEM, "previousTableInput": Binary(b"")},
        id="previous-snapshot-that-is-empty",
    ),
    pytest.param(
        without(CHANGE_ITEM, "observedFingerprint"), id="missing-observed-fingerprint"
    ),
    pytest.param(
        {**CHANGE_ITEM, "sampleObject": WITHOUT_ETAG_OBJECT_ITEM},
        id="sample-object-without-etag",
    ),
    pytest.param(
        {**CHANGE_ITEM, "sampleObject": {**SAMPLE_OBJECT_ITEM, "sequencer": 7}},
        id="sample-object-sequencer-that-is-not-text",
    ),
]
UNDECODABLE_SCHEMAS = [
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"name": "id", "type": NOT_A_HIVE_TYPE}]},
        id="unparseable-column-type",
    ),
    pytest.param(without(SCHEMA_ITEM, "firstSeenObject"), id="missing-first-object"),
    pytest.param({**SCHEMA_ITEM, "firstSeenAt": UNREADABLE_TEXT}, id="unreadable-time"),
]
ItemRead = Callable[[DynamoStateStore], object]
CHANGE_READS: dict[str, ItemRead] = {
    "find-change": lambda store: store.find_change(INVENTORY, "change-1"),
    "changes": lambda store: list(store.changes(INVENTORY)),
    "changes-with-status": lambda store: list(
        store.changes(INVENTORY, ChangeStatus.PROPOSED)
    ),
}
PARTITION_READS: dict[str, ItemRead] = {
    "find-partition": lambda store: store.find_partition(INVENTORY, OCTOBER),
    "partitions-with-status": lambda store: list(
        store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
    ),
}
SCHEMA_READS: dict[str, ItemRead] = {
    "remembered-schema": lambda store: store.remembered_schema(
        INVENTORY, SCHEMA.fingerprint()
    ),
    "remembered-schema-record": lambda store: store.remembered_schema_record(
        INVENTORY, SCHEMA.fingerprint()
    ),
}
UNREADABLE_PROVENANCES: dict[str, object] = {
    "stored-as-text": "active",
    "stored-as-a-list": [PROVENANCE_ITEM],
    "stored-as-null": None,
    "stored-as-a-number": 7,
    "that-is-an-empty-map": {},
    "without-mode": without(PROVENANCE_ITEM, "mode"),
    "with-an-unknown-mode": {**PROVENANCE_ITEM, "mode": "vanished"},
    "with-a-mode-in-upper-case": {**PROVENANCE_ITEM, "mode": "ACTIVE"},
    "with-a-mode-stored-as-a-number": {**PROVENANCE_ITEM, "mode": 1},
    "with-a-mode-stored-as-null": {**PROVENANCE_ITEM, "mode": None},
    "without-origin": without(PROVENANCE_ITEM, "origin"),
    "with-an-unknown-origin": {**PROVENANCE_ITEM, "origin": "vanished"},
    "with-an-origin-in-upper-case": {**PROVENANCE_ITEM, "origin": "NOTIFICATION"},
    "with-an-origin-stored-as-a-number": {**PROVENANCE_ITEM, "origin": 1},
    "with-an-origin-stored-as-null": {**PROVENANCE_ITEM, "origin": None},
    "without-correlation-id": without(PROVENANCE_ITEM, "correlationId"),
    "with-a-blank-correlation-id": {**PROVENANCE_ITEM, "correlationId": ""},
    "with-a-whitespace-only-correlation-id": {
        **PROVENANCE_ITEM,
        "correlationId": "  ",
    },
    "with-a-correlation-id-stored-as-a-number": {
        **PROVENANCE_ITEM,
        "correlationId": 7,
    },
    "with-a-correlation-id-stored-as-a-boolean": {
        **PROVENANCE_ITEM,
        "correlationId": True,
    },
    "with-a-correlation-id-stored-as-null": {
        **PROVENANCE_ITEM,
        "correlationId": None,
    },
}
UNREADABLE_STAMP_TEXTS: dict[str, object] = {
    "blank": "",
    "whitespace-only": "   ",
    "stored-as-a-number": 7,
    "stored-as-a-boolean": True,
    "stored-as-a-list": [BASE_CHANGE_ID],
    "stored-as-null": None,
}
UNREADABLE_CHANGE_STAMPS = [
    *[
        pytest.param({**CHANGE_ITEM, "provenance": stored}, id=f"provenance-{name}")
        for name, stored in UNREADABLE_PROVENANCES.items()
    ],
    *[
        pytest.param(
            {**CHANGE_ITEM, "baseChangeId": stored}, id=f"base-change-id-{name}"
        )
        for name, stored in UNREADABLE_STAMP_TEXTS.items()
    ],
    *[
        pytest.param(
            {**CHANGE_ITEM, "baseFingerprint": stored}, id=f"base-fingerprint-{name}"
        )
        for name, stored in UNREADABLE_STAMP_TEXTS.items()
    ],
]
UNREADABLE_CHANGE_ATTRIBUTES = [
    pytest.param(
        {**CHANGE_ITEM, "sampleObject": {**SAMPLE_OBJECT_ITEM, "size": "2048"}},
        id="size-stored-as-text",
    ),
    pytest.param(
        {**CHANGE_ITEM, "sampleObject": {**SAMPLE_OBJECT_ITEM, "size": True}},
        id="size-stored-as-boolean",
    ),
    pytest.param(
        {**CHANGE_ITEM, "sampleObject": WITHOUT_SIZE_OBJECT_ITEM}, id="size-missing"
    ),
    pytest.param(
        {
            **CHANGE_ITEM,
            "sampleObject": {**SAMPLE_OBJECT_ITEM, "size": Decimal("2048.5")},
        },
        id="size-with-a-fraction",
    ),
    pytest.param(
        {
            **CHANGE_ITEM,
            "sampleObject": {**SAMPLE_OBJECT_ITEM, "size": Decimal("0.5")},
        },
        id="size-below-one",
    ),
    pytest.param(
        {**CHANGE_ITEM, "sampleObject": {**SAMPLE_OBJECT_ITEM, "size": Decimal(-1)}},
        id="size-negative",
    ),
    pytest.param(
        {**CHANGE_ITEM, "previousTableInput": "H4sIAAAAAAAA"},
        id="previous-snapshot-stored-as-text",
    ),
    pytest.param(
        {**CHANGE_ITEM, "previousTableInput": 7},
        id="previous-snapshot-stored-as-number",
    ),
    pytest.param(
        {**CHANGE_ITEM, "changes": {"kind": ChangeKind.COLUMN_ADDED.value}},
        id="changes-stored-as-a-map",
    ),
    pytest.param({**CHANGE_ITEM, "changes": "discount"}, id="changes-stored-as-text"),
    pytest.param(
        {**CHANGE_ITEM, "changes": ["discount"]}, id="change-that-is-not-a-map"
    ),
    *UNREADABLE_CHANGE_STAMPS,
]
UNREADABLE_PARTITION_ATTRIBUTES = [
    pytest.param(
        {**PARTITION_ITEM, "partitionKeys": {"year": "2026"}}, id="keys-stored-as-a-map"
    ),
    pytest.param({**PARTITION_ITEM, "partitionKeys": "year"}, id="keys-stored-as-text"),
    pytest.param(
        {**PARTITION_ITEM, "partitionKeys": [2026, 10]}, id="keys-that-are-not-text"
    ),
    pytest.param({**PARTITION_ITEM, "location": 7}, id="location-stored-as-a-number"),
]
UNREADABLE_SCHEMA_ATTRIBUTES = [
    pytest.param(
        {**SCHEMA_ITEM, "firstSeenObject": {**SAMPLE_OBJECT_ITEM, "size": "2048"}},
        id="size-stored-as-text",
    ),
    pytest.param(
        {**SCHEMA_ITEM, "firstSeenObject": {**SAMPLE_OBJECT_ITEM, "size": True}},
        id="size-stored-as-boolean",
    ),
    pytest.param(
        {
            **SCHEMA_ITEM,
            "firstSeenObject": {**SAMPLE_OBJECT_ITEM, "size": Decimal("2048.5")},
        },
        id="size-with-a-fraction",
    ),
    pytest.param(
        {
            **SCHEMA_ITEM,
            "firstSeenObject": {**SAMPLE_OBJECT_ITEM, "size": Decimal("0.5")},
        },
        id="size-below-one",
    ),
    pytest.param(
        {**SCHEMA_ITEM, "firstSeenObject": {**SAMPLE_OBJECT_ITEM, "size": Decimal(-1)}},
        id="size-negative",
    ),
    pytest.param(
        {**SCHEMA_ITEM, "firstSeenObject": "etag-1"}, id="first-object-stored-as-text"
    ),
    pytest.param(without(SCHEMA_ITEM, "firstSeenAt"), id="first-time-missing"),
    pytest.param({**SCHEMA_ITEM, "firstSeenAt": 7}, id="first-time-stored-as-number"),
    pytest.param(
        {**SCHEMA_ITEM, "columns": {"name": "id", "type": "string"}},
        id="columns-stored-as-a-map",
    ),
    pytest.param({**SCHEMA_ITEM, "columns": "id string"}, id="columns-stored-as-text"),
    pytest.param({**SCHEMA_ITEM, "columns": ["id"]}, id="column-that-is-not-a-map"),
    pytest.param(without(SCHEMA_ITEM, "columns"), id="columns-missing"),
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"type": "string"}]}, id="column-without-a-name"
    ),
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"name": "id"}]}, id="column-without-a-type"
    ),
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"name": 7, "type": "string"}]},
        id="column-name-that-is-not-text",
    ),
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"name": "id", "type": 7}]},
        id="column-type-that-is-not-text",
    ),
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"name": "  ", "type": "string"}]},
        id="column-with-a-blank-name",
    ),
    pytest.param(
        {
            **SCHEMA_ITEM,
            "columns": [{"name": "id", "type": "string", "comment": 7}],
        },
        id="column-comment-that-is-not-text",
    ),
    pytest.param(
        {
            **SCHEMA_ITEM,
            "columns": [
                {"name": "id", "type": "string"},
                {"name": "id", "type": "bigint"},
            ],
        },
        id="duplicate-columns",
    ),
    pytest.param(
        {
            **SCHEMA_ITEM,
            "columns": [
                {"name": "id", "type": "string"},
                {"name": "ID", "type": "string"},
            ],
        },
        id="columns-differing-only-in-case",
    ),
]
CHAINED_FAILURES = [
    pytest.param(
        {**PARTITION_ITEM, "status": "vanished"},
        PARTITION_READS["find-partition"],
        id="unknown-partition-status",
    ),
    pytest.param(
        {**PARTITION_ITEM, "updatedAt": UNREADABLE_TEXT},
        PARTITION_READS["partitions-with-status"],
        id="unreadable-partition-timestamp",
    ),
    pytest.param(
        {**CHANGE_ITEM, "status": "vanished"},
        CHANGE_READS["find-change"],
        id="unknown-change-status",
    ),
    pytest.param(
        {**CHANGE_ITEM, "previousTableInput": Binary(NOT_GZIP)},
        CHANGE_READS["changes"],
        id="previous-snapshot-that-is-not-gzip",
    ),
    pytest.param(
        {**CHANGE_ITEM, "changes": [{**CHANGE_ENTRY, "requested": "vanished"}]},
        CHANGE_READS["find-change"],
        id="unknown-requested-action",
    ),
    pytest.param(
        {**CHANGE_ITEM, "changes": [{**CHANGE_ENTRY, "effective": "vanished"}]},
        CHANGE_READS["find-change"],
        id="unknown-effective-action",
    ),
    pytest.param(
        {**CHANGE_ITEM, "changes": [without(CHANGE_ENTRY, "requested")]},
        CHANGE_READS["find-change"],
        id="missing-requested-action",
    ),
    pytest.param(
        {
            **CHANGE_ITEM,
            "changes": [{**CHANGE_ENTRY, "effective": EvolutionAction.PROPOSE.value}],
        },
        CHANGE_READS["find-change"],
        id="different-actions-without-a-reason",
    ),
    pytest.param(
        {**SCHEMA_ITEM, "columns": [{"name": "id", "type": NOT_A_HIVE_TYPE}]},
        SCHEMA_READS["remembered-schema"],
        id="unparseable-column-type",
    ),
]


VOID_TYPES = [
    pytest.param("void", id="void"),
    pytest.param("array<void>", id="array-of-void"),
    pytest.param("map<string,void>", id="map-to-void"),
    pytest.param("struct<a:void>", id="struct-with-void-field"),
]


class TestDynamoStateStoreStoredBottomTypes:
    @pytest.mark.parametrize("read", CHANGE_READS.values(), ids=CHANGE_READS.keys())
    @pytest.mark.parametrize("type_text", VOID_TYPES)
    def test_a_change_whose_catalog_type_holds_void_is_refused(
        self, table: Table, store: DynamoStateStore, type_text: str, read: ItemRead
    ) -> None:
        put_raw(
            table,
            {**CHANGE_ITEM, "changes": [{**CHANGE_ENTRY, "catalogType": type_text}]},
        )

        with pytest.raises(StateError):
            read(store)

    @pytest.mark.parametrize("read", SCHEMA_READS.values(), ids=SCHEMA_READS.keys())
    @pytest.mark.parametrize("type_text", VOID_TYPES)
    def test_a_remembered_schema_whose_column_type_holds_void_is_refused(
        self, table: Table, store: DynamoStateStore, type_text: str, read: ItemRead
    ) -> None:
        put_raw(
            table,
            {**SCHEMA_ITEM, "columns": [{"name": "unknown", "type": type_text}]},
        )

        with pytest.raises(StateError):
            read(store)

    def test_a_change_observing_void_inside_a_struct_reads_back_with_the_null_type_at_depth(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(
            table,
            {
                **CHANGE_ITEM,
                "changes": [{**CHANGE_ENTRY, "observedType": "struct<a:void>"}],
            },
        )

        found = store.find_change(INVENTORY, "change-1")

        assert found is not None
        assert found.changes[0].change.observed_type == StructType(
            (StructField("a", NULL_TYPE),)
        )


class TestDynamoStateStoreUndecodableItems:
    @pytest.mark.parametrize("item", UNDECODABLE_PARTITIONS)
    def test_an_undecodable_partition_is_reported_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(lambda: store.find_partition(INVENTORY, OCTOBER))

        assert PARTITIONS_PK in message
        assert OCTOBER_SORT_KEY in message

    def test_listing_partitions_reports_an_undecodable_partition(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, without(PARTITION_ITEM, "location"))

        message = message_of_failure(
            lambda: list(
                store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
            )
        )

        assert PARTITIONS_PK in message
        assert OCTOBER_SORT_KEY in message

    @pytest.mark.parametrize("item", UNDECODABLE_CHANGES)
    def test_listing_changes_reports_an_undecodable_change_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(lambda: list(store.changes(INVENTORY)))

        assert INVENTORY_PK in message
        assert CHANGE_SORT_KEY in message

    def test_finding_a_change_reports_an_undecodable_change_with_its_keys(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, {**CHANGE_ITEM, "status": "vanished"})

        message = message_of_failure(lambda: store.find_change(INVENTORY, "change-1"))

        assert INVENTORY_PK in message
        assert CHANGE_SORT_KEY in message

    @pytest.mark.parametrize("item", UNDECODABLE_SCHEMAS)
    def test_an_undecodable_remembered_schema_is_reported_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(
            lambda: store.remembered_schema(INVENTORY, SCHEMA.fingerprint())
        )

        assert INVENTORY_PK in message
        assert SCHEMA_SORT_KEY in message

    @pytest.mark.parametrize("read", CHANGE_READS.values(), ids=CHANGE_READS.keys())
    @pytest.mark.parametrize("item", UNREADABLE_CHANGE_ATTRIBUTES)
    def test_a_change_with_an_unreadable_attribute_is_reported_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem, read: ItemRead
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(lambda: read(store))

        assert INVENTORY_PK in message
        assert CHANGE_SORT_KEY in message

    @pytest.mark.parametrize(
        "read", PARTITION_READS.values(), ids=PARTITION_READS.keys()
    )
    @pytest.mark.parametrize("item", UNREADABLE_PARTITION_ATTRIBUTES)
    def test_a_partition_with_an_unreadable_attribute_is_reported_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem, read: ItemRead
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(lambda: read(store))

        assert PARTITIONS_PK in message
        assert OCTOBER_SORT_KEY in message

    @pytest.mark.parametrize("read", SCHEMA_READS.values(), ids=SCHEMA_READS.keys())
    @pytest.mark.parametrize("item", UNREADABLE_SCHEMA_ATTRIBUTES)
    def test_a_remembered_schema_with_an_unreadable_attribute_is_reported_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem, read: ItemRead
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(lambda: read(store))

        assert INVENTORY_PK in message
        assert SCHEMA_SORT_KEY in message

    @pytest.mark.parametrize(("item", "read"), CHAINED_FAILURES)
    def test_an_item_failing_to_decode_chains_the_original_error(
        self, table: Table, store: DynamoStateStore, item: StoredItem, read: ItemRead
    ) -> None:
        put_raw(table, item)

        with pytest.raises(StateError) as raised:
            read(store)

        assert raised.value.__cause__ is not None

    def test_finding_a_change_ignores_an_undecodable_change_with_another_id(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, without(CHANGE_ITEM, "sampleObject"))
        store.record_change(change_record("change-2"))

        found = store.find_change(INVENTORY, "change-2")

        assert found == change_record("change-2")

    def test_listing_changes_by_status_ignores_an_undecodable_change_of_another_status(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, without(CHANGE_ITEM, "sampleObject"))
        applied = change_record("change-2", status=ChangeStatus.APPLIED)
        store.record_change(applied)

        listed = list(store.changes(INVENTORY, ChangeStatus.APPLIED))

        assert listed == [applied]

    def test_listing_partitions_by_status_ignores_an_undecodable_partition_of_another_status(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, without(PARTITION_ITEM, "location"))
        removed = partition_in(PartitionStatus.REMOVED, NOVEMBER)
        store.save_partition(removed)

        listed = list(store.partitions_with_status(INVENTORY, PartitionStatus.REMOVED))

        assert listed == [removed]


UNDECODABLE_RUNS = [
    pytest.param(without(RUN_ITEM, "kind"), id="missing-kind"),
    pytest.param(run_item_with(kind="vanished"), id="unknown-kind"),
    pytest.param(run_item_with(kind=7), id="kind-stored-as-a-number"),
    pytest.param(without(RUN_ITEM, "table"), id="missing-table"),
    pytest.param(run_item_with(table="inventory"), id="table-without-a-database"),
    pytest.param(
        run_item_with(table="example_db.inventory.extra"),
        id="table-with-too-many-parts",
    ),
    pytest.param(run_item_with(table="example_db."), id="table-with-a-blank-name"),
    pytest.param(run_item_with(table=7), id="table-stored-as-a-number"),
    pytest.param(without(RUN_ITEM, "startedAt"), id="missing-start"),
    pytest.param(without(RUN_ITEM, "finishedAt"), id="missing-finish"),
    pytest.param(run_item_with(startedAt=UNREADABLE_TEXT), id="unreadable-start"),
    pytest.param(run_item_with(finishedAt=UNREADABLE_TEXT), id="unreadable-finish"),
    pytest.param(run_item_with(startedAt=7), id="start-stored-as-a-number"),
    pytest.param(
        run_item_with(finishedAt=ONE_MINUTE_EARLIER_TEXT), id="finished-before-start"
    ),
    pytest.param(without(RUN_ITEM, "summary"), id="missing-summary"),
    pytest.param(run_item_with(summary="succeeded"), id="summary-stored-as-text"),
    pytest.param(
        run_item_with(summary=[RUN_SUMMARY_ITEM]), id="summary-stored-as-a-list"
    ),
    pytest.param(run_item_without_summary_attributes("scope"), id="missing-scope"),
    pytest.param(run_item_without_summary_attributes("status"), id="missing-status"),
    pytest.param(run_item_without_summary_attributes("applied"), id="missing-applied"),
    pytest.param(
        run_item_without_summary_attributes("succeeded"), id="missing-succeeded"
    ),
    pytest.param(run_item_without_summary_attributes("failed"), id="missing-failed"),
    pytest.param(run_item_with_summary_attributes(scope=" "), id="blank-scope"),
    pytest.param(run_item_with_summary_attributes(status=" "), id="blank-status"),
    pytest.param(run_item_with_summary_attributes(scope=7), id="scope-as-a-number"),
    pytest.param(run_item_with_summary_attributes(status=7), id="status-as-a-number"),
    pytest.param(
        run_item_with_summary_attributes(applied="true"), id="applied-stored-as-text"
    ),
    pytest.param(
        run_item_with_summary_attributes(applied=1), id="applied-stored-as-a-number"
    ),
    pytest.param(
        run_item_with_summary_attributes(succeeded="6"), id="succeeded-stored-as-text"
    ),
    pytest.param(
        run_item_with_summary_attributes(succeeded=True),
        id="succeeded-stored-as-a-boolean",
    ),
    pytest.param(
        run_item_with_summary_attributes(succeeded=Decimal("1.5")),
        id="succeeded-with-a-fraction",
    ),
    pytest.param(
        run_item_with_summary_attributes(succeeded=-1), id="negative-succeeded"
    ),
    pytest.param(
        run_item_with_summary_attributes(failed="0"), id="failed-stored-as-text"
    ),
    pytest.param(run_item_with_summary_attributes(failed=-1), id="negative-failed"),
    pytest.param(
        run_item_without_summary_attributes("outcomes"), id="missing-outcomes"
    ),
    pytest.param(
        run_item_with_summary_attributes(outcomes="registered"),
        id="outcomes-stored-as-text",
    ),
    pytest.param(
        run_item_with_summary_attributes(outcomes=[3]), id="outcomes-stored-as-a-list"
    ),
    pytest.param(
        run_item_with_summary_attributes(outcomes={"registered": "3"}),
        id="outcome-stored-as-text",
    ),
    pytest.param(
        run_item_with_summary_attributes(outcomes={"registered": -1}),
        id="negative-outcome",
    ),
    pytest.param(
        run_item_with_summary_attributes(outcomes={"registered": Decimal("1.5")}),
        id="outcome-with-a-fraction",
    ),
    pytest.param(
        run_item_with_summary_attributes(outcomes={" ": 1}), id="blank-outcome-name"
    ),
    pytest.param(run_item_with_summary_attributes(error=" "), id="blank-error"),
    pytest.param(run_item_with_summary_attributes(error=7), id="error-as-a-number"),
    pytest.param(run_item_with_summary_attributes(cause=" "), id="blank-cause"),
    pytest.param(run_item_with_summary_attributes(cause=7), id="cause-as-a-number"),
]


class TestDynamoStateStoreUndecodableRuns:
    @pytest.mark.parametrize("item", UNDECODABLE_RUNS)
    def test_an_undecodable_run_is_reported_with_its_keys(
        self, table: Table, store: DynamoStateStore, item: StoredItem
    ) -> None:
        put_raw(table, item)

        message = message_of_failure(lambda: store.find_run(RUN_ID))

        assert RUN_PK in message
        assert RUN_SORT_KEY in message

    def test_an_undecodable_run_does_not_disturb_the_listings_of_changes_and_partitions(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        put_raw(table, without(RUN_ITEM, "kind"))

        assert list(store.changes(INVENTORY)) == []
        assert [
            list(store.partitions_with_status(INVENTORY, status))
            for status in PartitionStatus
        ] == [[] for _ in PartitionStatus]


class TestDynamoStateStoreWholeNumbersWithZeroFraction:
    def test_a_sample_object_size_stored_with_a_zero_fraction_is_read_as_a_whole_number(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        sample = {**SAMPLE_OBJECT_ITEM, "size": Decimal("2048.0")}
        put_raw(table, {**CHANGE_ITEM, "sampleObject": sample})

        found = store.find_change(INVENTORY, "change-1")

        assert found is not None
        assert found.sample_object.size == 2048

    def test_a_first_seen_object_size_stored_with_a_zero_fraction_is_read_as_a_whole_number(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        first_seen = {**SAMPLE_OBJECT_ITEM, "size": Decimal("2048.0")}
        put_raw(table, {**SCHEMA_ITEM, "firstSeenObject": first_seen})

        remembered = store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint())

        assert remembered is not None
        assert remembered.first_seen.size == 2048


@pytest.mark.parametrize("site", OBJECT_SITES)
class TestDynamoStateStoreObjectGenerations:
    @pytest.mark.parametrize("typed", TYPED_OBJECTS)
    def test_an_object_is_read_back_with_its_generation_version_id_and_checksum(
        self, store: DynamoStateStore, site: ObjectSite, typed: TypedObject
    ) -> None:
        site.remember(store, typed.version)

        read_back = site.read(store)

        assert (read_back.generation, read_back.version_id, read_back.checksum) == (
            typed.generation,
            typed.version.version_id,
            typed.version.checksum,
        )

    @pytest.mark.parametrize("typed", TYPED_OBJECTS)
    def test_an_object_is_stored_with_a_version_id_and_checksum_only_when_it_has_them(
        self,
        table: Table,
        store: DynamoStateStore,
        site: ObjectSite,
        typed: TypedObject,
    ) -> None:
        site.remember(store, typed.version)

        item = raw_item(table, INVENTORY_PK, site.sort_key)

        assert item[site.attribute] == {**SAMPLE_OBJECT_ITEM, **typed.attributes}

    def test_an_object_stored_without_a_version_id_or_checksum_is_read_back_with_an_etag_generation(
        self, table: Table, store: DynamoStateStore, site: ObjectSite
    ) -> None:
        put_raw(table, site.legacy_item)

        read_back = site.read(store)

        assert (read_back.generation, read_back.version_id, read_back.checksum) == (
            LEGACY_GENERATION,
            None,
            None,
        )


class TestDynamoStateStoreListingsSpanningPages:
    def test_changes_spanning_several_pages_are_all_listed_oldest_first(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        recorded = record_bulky_changes(store, table)

        listed = list(store.changes(INVENTORY))

        assert listed == recorded

    def test_changes_filtered_by_status_continue_past_pages_without_a_match(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        recorded = record_bulky_changes(store, table)

        applied = list(store.changes(INVENTORY, ChangeStatus.APPLIED))

        assert applied == [recorded[-1]]

    def test_a_change_on_a_later_page_is_found(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        recorded = record_bulky_changes(store, table)

        found = store.find_change(INVENTORY, recorded[-1].id)

        assert found == recorded[-1]

    def test_a_missing_change_is_not_found_after_every_page(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        record_bulky_changes(store, table)

        assert store.find_change(INVENTORY, "change-99") is None

    def test_partitions_spanning_several_pages_are_all_listed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        saved = save_bulky_partitions(store, table)
        registered = {
            state for state in saved if state.status is PartitionStatus.REGISTERED
        }

        listed = set(
            store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
        )

        assert listed == registered

    def test_partitions_filtered_by_status_continue_past_pages_without_a_match(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        saved = save_bulky_partitions(store, table)

        quarantined = list(
            store.partitions_with_status(INVENTORY, PartitionStatus.QUARANTINED)
        )

        assert quarantined == [saved[-1]]


class TestDynamoStateStoreLaziness:
    def test_listing_changes_makes_no_request_until_it_is_consumed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with Stubber(table.meta.client):
            listing = store.changes(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_changes_read_one_page_when_one_change_is_consumed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        first, _ = stored_changes(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            listing = store.changes(INVENTORY)

            consumed = next(listing)

            stubber.assert_no_pending_responses()
        assert consumed.id == "change-1"

    def test_changes_continue_with_the_next_page_and_stop_after_the_last(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        first, second = stored_changes(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            stubber.add_response("query", query_page([second]))

            listed = change_ids(store.changes(INVENTORY))

            stubber.assert_no_pending_responses()
        assert listed == ["change-1", "change-2"]

    @pytest.mark.parametrize("status", [None, ChangeStatus.PROPOSED])
    def test_changes_continue_past_a_page_without_any_change(
        self, table: Table, store: DynamoStateStore, status: ChangeStatus | None
    ) -> None:
        stored, _ = stored_changes(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([], continuation=stored))
            stubber.add_response("query", query_page([stored]))

            listed = change_ids(store.changes(INVENTORY, status))

            stubber.assert_no_pending_responses()
        assert listed == ["change-1"]

    def test_finding_a_change_stops_at_the_page_that_has_it(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        stored, _ = stored_changes(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([stored], continuation=stored))

            found = store.find_change(INVENTORY, "change-1")

            stubber.assert_no_pending_responses()
        assert found is not None
        assert found.id == "change-1"

    def test_finding_a_change_continues_past_a_page_without_it(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        stored, _ = stored_changes(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([], continuation=stored))
            stubber.add_response("query", query_page([stored]))

            found = store.find_change(INVENTORY, "change-1")

            stubber.assert_no_pending_responses()
        assert found is not None
        assert found.id == "change-1"

    def test_a_change_missing_from_every_page_is_not_found(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        stored, _ = stored_changes(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([], continuation=stored))
            stubber.add_response("query", query_page([]))

            found = store.find_change(INVENTORY, "change-99")

            stubber.assert_no_pending_responses()
        assert found is None

    def test_listing_partitions_makes_no_request_until_it_is_consumed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        with Stubber(table.meta.client):
            listing = store.partitions_with_status(
                INVENTORY, PartitionStatus.REGISTERED
            )

        assert isinstance(listing, Iterator)

    def test_partitions_read_one_page_when_one_partition_is_consumed(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        first, _ = stored_partitions(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            listing = store.partitions_with_status(
                INVENTORY, PartitionStatus.REGISTERED
            )

            consumed = next(listing)

            stubber.assert_no_pending_responses()
        assert consumed.partition.values == ("2026", "01")

    def test_partitions_continue_with_the_next_page_and_stop_after_the_last(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        first, second = stored_partitions(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([first], continuation=first))
            stubber.add_response("query", query_page([second]))

            listed = list(
                store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
            )

            stubber.assert_no_pending_responses()
        assert [state.partition.values for state in listed] == [
            ("2026", "01"),
            ("2026", "02"),
        ]

    def test_partitions_continue_past_a_page_without_any_partition(
        self, table: Table, store: DynamoStateStore
    ) -> None:
        stored, _ = stored_partitions(store, table, 2)
        with Stubber(table.meta.client) as stubber:
            stubber.add_response("query", query_page([], continuation=stored))
            stubber.add_response("query", query_page([stored]))

            listed = list(
                store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
            )

            stubber.assert_no_pending_responses()
        assert [state.partition.values for state in listed] == [("2026", "01")]


@dataclass(frozen=True, slots=True)
class StoreOperation:
    name: str
    request: str
    run: Callable[[DynamoStateStore], object]


STORE_WRITES = [
    StoreOperation(
        "remember-schema",
        "put_item",
        lambda store: store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT),
    ),
    StoreOperation(
        "record-change",
        "transact_write_items",
        lambda store: store.record_change(change_record()),
    ),
    StoreOperation(
        "add-change",
        "transact_write_items",
        lambda store: store.add_change(change_record()),
    ),
    StoreOperation(
        "save-partition",
        "put_item",
        lambda store: store.save_partition(registered_partition()),
    ),
    StoreOperation(
        "record-run", "put_item", lambda store: store.record_run(run_record())
    ),
]
STORE_READS = [
    StoreOperation(
        "remembered-schema",
        "get_item",
        lambda store: store.remembered_schema(INVENTORY, SCHEMA.fingerprint()),
    ),
    StoreOperation(
        "remembered-schema-record",
        "get_item",
        lambda store: store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint()),
    ),
    StoreOperation(
        "find-partition",
        "get_item",
        lambda store: store.find_partition(INVENTORY, OCTOBER),
    ),
    StoreOperation(
        "find-change", "query", lambda store: store.find_change(INVENTORY, "change-1")
    ),
    StoreOperation("changes", "query", lambda store: list(store.changes(INVENTORY))),
    StoreOperation(
        "changes-with-status",
        "query",
        lambda store: list(store.changes(INVENTORY, ChangeStatus.APPLIED)),
    ),
    StoreOperation(
        "partitions-with-status",
        "query",
        lambda store: list(
            store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
        ),
    ),
    StoreOperation("find-run", "get_item", lambda store: store.find_run(RUN_ID)),
]
STORE_WRITE_NAMES = [operation.name for operation in STORE_WRITES]
STORE_READ_NAMES = [operation.name for operation in STORE_READS]


def expression_parts(request: WireRequest) -> list[Mapping[str, object]]:
    if request.operation != TRANSACT_WRITE_ITEMS:
        return [request.body]
    transact_items = request.body["TransactItems"]
    assert isinstance(transact_items, list)
    parts: list[Mapping[str, object]] = []
    for transact_item in transact_items:
        assert isinstance(transact_item, dict)
        parts.append(transact_item["Put"])

    return parts


def declared_placeholders(part: Mapping[str, object], attribute: str) -> set[str]:
    declared = part.get(attribute, {})
    assert isinstance(declared, dict)

    return set(declared)


def used_placeholders(part: Mapping[str, object], pattern: re.Pattern[str]) -> set[str]:
    used: set[str] = set()
    for attribute in EXPRESSION_ATTRIBUTES:
        expression = part.get(attribute)
        if isinstance(expression, str):
            used.update(pattern.findall(expression))

    return used


class TestDynamoStateStoreRequests:
    @pytest.mark.parametrize("operation", STORE_READS, ids=STORE_READ_NAMES)
    def test_reads_ask_for_strongly_consistent_results(
        self,
        store: DynamoStateStore,
        recorded_requests: list[RecordedRequest],
        operation: StoreOperation,
    ) -> None:
        operation.run(store)

        assert recorded_requests
        assert all(
            request.parameters.get("ConsistentRead") is True
            for request in recorded_requests
        )

    @pytest.mark.parametrize(
        "operation",
        [*STORE_WRITES, *STORE_READS],
        ids=[*STORE_WRITE_NAMES, *STORE_READ_NAMES],
    )
    def test_every_placeholder_a_request_declares_is_used_and_every_one_it_uses_is_declared(
        self,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
        operation: StoreOperation,
    ) -> None:
        operation.run(store)

        assert wire_requests
        for request in wire_requests:
            for part in expression_parts(request):
                assert declared_placeholders(
                    part, "ExpressionAttributeNames"
                ) == used_placeholders(part, NAME_PLACEHOLDER)
                assert declared_placeholders(
                    part, "ExpressionAttributeValues"
                ) == used_placeholders(part, VALUE_PLACEHOLDER)


class TestDynamoStateStoreRunRequests:
    def test_recording_a_run_is_one_unconditional_put_of_the_run_item(
        self, store: DynamoStateStore, wire_requests: list[WireRequest]
    ) -> None:
        store.record_run(run_record())

        assert [request.operation for request in wire_requests] == [PUT_ITEM]
        body = wire_requests[0].body
        assert body["TableName"] == TABLE_NAME
        assert body["Item"] == wire(RUN_ITEM)
        assert "ConditionExpression" not in body

    def test_recording_a_run_again_is_again_one_put_with_nothing_read_first(
        self, store: DynamoStateStore, wire_requests: list[WireRequest]
    ) -> None:
        store.record_run(run_record())
        wire_requests.clear()

        store.record_run(run_record(summary=replace(RUN_SUMMARY, succeeded=8)))

        assert [request.operation for request in wire_requests] == [PUT_ITEM]

    @pytest.mark.parametrize(
        "run_id", [RUN_ID, UNKNOWN_RUN_ID], ids=["known", "unknown"]
    )
    def test_finding_a_run_is_one_strongly_consistent_get_of_its_summary_item(
        self,
        table: Table,
        store: DynamoStateStore,
        wire_requests: list[WireRequest],
        run_id: str,
    ) -> None:
        put_raw(table, RUN_ITEM)
        wire_requests.clear()

        store.find_run(run_id)

        assert [request.operation for request in wire_requests] == [GET_ITEM]
        body = wire_requests[0].body
        assert body["TableName"] == TABLE_NAME
        assert body["Key"] == wire({"pk": f"RUN#{run_id}", "sk": RUN_SORT_KEY})
        assert body["ConsistentRead"] is True


class TestDynamoStateStoreInfrastructureFailures:
    @pytest.mark.parametrize("operation", STORE_WRITES, ids=STORE_WRITE_NAMES)
    def test_a_throttled_write_is_not_swallowed(
        self, table: Table, store: DynamoStateStore, operation: StoreOperation
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error(operation.request, THROTTLING)

            with pytest.raises(ClientError) as raised:
                operation.run(store)

        assert raised.value.response["Error"]["Code"] == THROTTLING

    @pytest.mark.parametrize("operation", STORE_READS, ids=STORE_READ_NAMES)
    def test_a_throttled_read_is_not_swallowed(
        self, table: Table, store: DynamoStateStore, operation: StoreOperation
    ) -> None:
        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error(operation.request, THROTTLING)

            with pytest.raises(ClientError) as raised:
                operation.run(store)

        assert raised.value.response["Error"]["Code"] == THROTTLING
