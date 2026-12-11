import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from io import BytesIO
from typing import NoReturn

import boto3
import pytest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    CredentialRetrievalError,
    EndpointConnectionError,
    IncompleteReadError,
    NoCredentialsError,
    PartialCredentialsError,
    ProxyConnectionError,
    ReadTimeoutError,
    ResponseStreamingError,
    SSLError,
)
from botocore.response import StreamingBody
from botocore.stub import Stubber
from crawlio.adapters.aws.client_config import client_config
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.aws.dynamo_state_store import DynamoStateStore
from crawlio.adapters.aws.eventbridge_sink import EventBridgeSink
from crawlio.adapters.aws.glue_catalog import GlueCatalog
from crawlio.adapters.aws.glue_table_versions import GlueTableVersions
from crawlio.adapters.aws.s3_archive import S3Archive
from crawlio.adapters.aws.s3_object_store import S3ObjectStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.domain.state import Claim, PartitionStatus, Receipt, ReceiptStatus
from crawlio.ports.archive import ArchivedObjectNotFound, ArchiveUnavailable
from crawlio.ports.byte_source import ObjectGenerationChanged
from crawlio.ports.catalog import CatalogConflict
from crawlio.ports.errors import OperatorActionRequired, TransientError
from crawlio.ports.event_sink import PublishResult
from crawlio.ports.receipt_store import ReceiptFenced
from mypy_boto3_dynamodb.service_resource import Table
from mypy_boto3_events import EventBridgeClient
from mypy_boto3_glue import GlueClient
from mypy_boto3_s3 import S3Client

from ...contracts.catalog_contract import (
    PARQUET_FORMAT,
    PARTITION_KEYS,
    SCHEMA_WITH_QUANTITY,
    TABLE_PARAMETERS,
    new_table,
    partition,
    table_location,
)
from ...contracts.catalog_contract import SCHEMA as CATALOG_SCHEMA
from ...contracts.event_sink_contract import (
    BATCH_BEYOND_ONE_REQUEST,
    EVENTBRIDGE_REQUEST_SIZE,
    ids_of,
    stray_object_envelopes,
)
from ...contracts.receipt_store_contract import (
    FORGED_TOKEN,
    INVENTORY,
    LEASE,
    NEWER_EVIDENCE,
    STAGED_ENVELOPES,
    START,
    STORED_SEQUENCER,
    VERSION,
)
from ...contracts.state_store_contract import (
    MOMENT,
    OCTOBER,
    SAMPLE_OBJECT,
    SCHEMA,
    change_record,
    registered_partition,
)
from .test_dynamo_receipt_store import (
    LIVE_LEASE_END,
    RawItem,
    expired_claim_item,
    finalized_item,
    refuse_next_write,
    stamped_receipt,
    wire,
)

ENDPOINT_URL = "https://service.us-east-1.amazonaws.com"
TABLE_NAME = "example-table"
BUS_NAME = "example-bus"
BODY_BYTES = 4
SINGLE_ATTEMPT = Config(retries={"mode": "standard", "total_max_attempts": 1})
ERROR_CLASSES_HELD = pytest.mark.xfail(
    strict=True,
    reason="Not yet implemented: AWS error classification as transient or operator-action",
)
S3_FORBIDDEN_HELD = pytest.mark.xfail(
    strict=True,
    reason="Not yet implemented: S3 source 403 as OperatorActionRequired",
)

SOURCE_VERSION = ObjectVersion(
    ObjectKey("example-lake", "lake/inventory/part-0.parquet"), 10, "etag-1"
)
INVENTORY_LOCATION = S3Location("example-lake", "lake/inventory/")
ARCHIVE_ROOT = S3Location("example-lake", "crawlio/archive/")
ARCHIVE_URI = "s3://example-lake/crawlio/archive/snapshots/change-1.json.gz"
HELD_CLAIM = Claim.acquired(VERSION, FORGED_TOKEN)
SNAPSHOT_TEXT = json.dumps(
    {
        "Name": INVENTORY.name,
        "StorageDescriptor": {
            "Columns": [{"Name": "id", "Type": "string"}],
            "Location": table_location(INVENTORY).uri,
        },
    }
)
SINK_ENVELOPES = stray_object_envelopes(1)
SINK_BATCH = stray_object_envelopes(BATCH_BEYOND_ONE_REQUEST)
SINK_SECOND_REQUEST = SINK_BATCH[
    EVENTBRIDGE_REQUEST_SIZE : 2 * EVENTBRIDGE_REQUEST_SIZE
]
ALL_SINK_ENTRIES_FAILED = PublishResult(frozenset(ids_of(SINK_ENVELOPES)))

TRANSIENT_CODES = [
    "Throttling",
    "ThrottlingException",
    "ThrottledException",
    "RequestThrottledException",
    "TooManyRequestsException",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "BandwidthLimitExceeded",
    "LimitExceededException",
    "RequestThrottled",
    "SlowDown",
    "PriorRequestNotComplete",
    "RequestTimeout",
    "RequestTimeoutException",
    "InternalError",
    "InternalFailure",
    "InternalServerError",
    "InternalServiceException",
    "InternalException",
    "ServiceUnavailable",
    "OperationTimeoutException",
]
OPERATOR_CODES = [
    "AccessDenied",
    "AccessDeniedException",
    "UnauthorizedOperation",
    "UnrecognizedClientException",
    "InvalidClientTokenId",
    "InvalidAccessKeyId",
    "SignatureDoesNotMatch",
    "ExpiredToken",
    "ExpiredTokenException",
    "MissingAuthenticationToken",
    "ResourceNotFoundException",
    "NoSuchBucket",
    "AWS.SimpleQueueService.NonExistentQueue",
    "QueueDoesNotExist",
    "KMSAccessDeniedException",
    "KMSDisabledException",
    "KMSNotFoundException",
    "KMSInvalidStateException",
    "GlueEncryptionException",
    "ResourceNumberLimitExceededException",
]


@dataclass(frozen=True, slots=True)
class Fault:
    code: str
    status: int
    cancellation_reasons: tuple[str, ...] = ()
    returned_item: Mapping[str, object] | None = None

    @property
    def reported_code(self) -> str:
        return self.code or str(self.status)

    @property
    def modeled_fields(self) -> dict[str, object] | None:
        fields: dict[str, object] = {}
        if self.cancellation_reasons:
            fields["CancellationReasons"] = [
                {"Code": code} for code in self.cancellation_reasons
            ]
        if self.returned_item is not None:
            fields["Item"] = dict(self.returned_item)

        return fields or None


@dataclass(frozen=True, slots=True)
class Faults:
    transient: Fault
    operator: Fault


@dataclass(frozen=True, slots=True)
class BotoFailure:
    build: Callable[[], BotoCoreError]

    @property
    def error_type(self) -> type[BotoCoreError]:
        return type(self.build())

    @property
    def name(self) -> str:
        return self.error_type.__name__


type Failure = Fault | BotoCoreError
type Stubbing = Callable[[Stubber], None]


def leave_unstubbed(_stubber: Stubber) -> None:
    return None


@dataclass(frozen=True, slots=True)
class Wiring:
    client: BaseClient
    call: Callable[[], object]


type Wire = Callable[[boto3.Session, Config], Wiring]


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    operation: str
    method: str
    wire: Wire
    faults: Faults
    prelude: Stubbing = leave_unstubbed
    aftermath: Stubbing = leave_unstubbed


def over_s3[Adapter](
    build: Callable[[S3Client], Adapter], act: Callable[[Adapter], object]
) -> Wire:
    def wire(session: boto3.Session, config: Config) -> Wiring:
        client = session.client("s3", config=config)
        adapter = build(client)

        return Wiring(client, lambda: act(adapter))

    return wire


def over_glue[Adapter](
    build: Callable[[GlueClient], Adapter], act: Callable[[Adapter], object]
) -> Wire:
    def wire(session: boto3.Session, config: Config) -> Wiring:
        client = session.client("glue", config=config)
        adapter = build(client)

        return Wiring(client, lambda: act(adapter))

    return wire


def over_events[Adapter](
    build: Callable[[EventBridgeClient], Adapter], act: Callable[[Adapter], object]
) -> Wire:
    def wire(session: boto3.Session, config: Config) -> Wiring:
        client = session.client("events", config=config)
        adapter = build(client)

        return Wiring(client, lambda: act(adapter))

    return wire


def over_table[Adapter](
    build: Callable[[Table], Adapter], act: Callable[[Adapter], object]
) -> Wire:
    def wire(session: boto3.Session, config: Config) -> Wiring:
        table = session.resource("dynamodb", config=config).Table(TABLE_NAME)
        adapter = build(table)

        return Wiring(table.meta.client, lambda: act(adapter))

    return wire


def archive_over(client: S3Client) -> S3Archive:
    return S3Archive(client, ARCHIVE_ROOT)


def receipt_store_over(table: Table) -> DynamoReceiptStore:
    return DynamoReceiptStore(table, ManualClock(START))


def sink_over(client: EventBridgeClient) -> EventBridgeSink:
    return EventBridgeSink(client, BUS_NAME)


def inventory_table() -> CatalogTable:
    return CatalogTable(
        INVENTORY,
        CATALOG_SCHEMA,
        PARTITION_KEYS,
        table_location(INVENTORY),
        PARQUET_FORMAT,
        TABLE_PARAMETERS,
        "7",
        SNAPSHOT_TEXT,
    )


def answering(method: str, response: Mapping[str, object]) -> Stubbing:
    def stub(stubber: Stubber) -> None:
        stubber.add_response(method, deepcopy(dict(response)))

    return stub


def accepting(entry_count: int) -> Stubbing:
    return answering(
        "put_events",
        {
            "FailedEntryCount": 0,
            "Entries": [
                {"EventId": f"event-{number}"} for number in range(entry_count)
            ],
        },
    )


def stored_with_status(status: str) -> Stubbing:
    return answering("get_item", {"Item": {"status": {"S": status}}})


NOTHING_STORED = answering("get_item", {})
STORED_BEFORE_A_REWRITE = answering(
    "get_item",
    {
        "Item": wire(
            {
                **finalized_item(ReceiptStatus.COMMITTED),
                "writeSequencer": STORED_SEQUENCER.value,
            }
        )
    },
)


def rewritable_after(lost_rounds: int) -> Stubbing:
    def stub(stubber: Stubber) -> None:
        for _ in range(lost_rounds):
            STORED_BEFORE_A_REWRITE(stubber)
            refuse_next_write(stubber)
        STORED_BEFORE_A_REWRITE(stubber)

    return stub


NEXT_PAGE_KEY = {"pk": {"S": "next-pk"}, "sk": {"S": "next-sk"}}
S3_FIRST_PAGE = answering(
    "list_objects_v2",
    {"IsTruncated": True, "NextContinuationToken": "next", "Contents": []},
)
GLUE_FIRST_PARTITION_PAGE = answering(
    "get_partitions", {"Partitions": [], "NextToken": "next"}
)
GLUE_FIRST_VERSION_PAGE = answering(
    "get_table_versions", {"TableVersions": [], "NextToken": "next"}
)
DYNAMO_FIRST_PAGE = answering(
    "query",
    {"Items": [], "Count": 0, "ScannedCount": 0, "LastEvaluatedKey": NEXT_PAGE_KEY},
)

S3_FAULTS = Faults(Fault("SlowDown", 503), Fault("AccessDenied", 403))
S3_SOURCE_HEAD_FAULTS = Faults(Fault("503", 503), Fault("ExpiredToken", 400))
S3_SOURCE_GET_FAULTS = Faults(Fault("SlowDown", 503), Fault("ExpiredToken", 400))
GLUE_FAULTS = Faults(
    Fault("ThrottlingException", 400), Fault("AccessDeniedException", 400)
)
DYNAMO_FAULTS = Faults(
    Fault("ProvisionedThroughputExceededException", 400),
    Fault("AccessDeniedException", 400),
)
EVENTS_FAULTS = Faults(
    Fault("ThrottlingException", 400), Fault("AccessDeniedException", 400)
)

CONDITION_FAILED = Fault("ConditionalCheckFailedException", 400)
ENTITY_NOT_FOUND = Fault("EntityNotFoundException", 400)
CONCURRENT_MODIFICATION = Fault("ConcurrentModificationException", 400)
ALREADY_EXISTS = Fault("AlreadyExistsException", 400)
PRECONDITION_FAILED = Fault("PreconditionFailed", 412)
NO_SUCH_KEY = Fault("NoSuchKey", 404)
BARE_NOT_FOUND = Fault("404", 404)
NO_SUCH_BUCKET = Fault("NoSuchBucket", 404)
FORBIDDEN = Fault("AccessDenied", 403)
FORBIDDEN_WITHOUT_A_CODE = Fault("403", 403)


def cancelled_by(*reasons: str) -> Fault:
    return Fault("TransactionCanceledException", 400, reasons)


def refused_with(stored: RawItem) -> Fault:
    return Fault(
        CONDITION_FAILED.code, CONDITION_FAILED.status, returned_item=wire(stored)
    )


S3_LIST_OBJECTS = Scenario(
    "s3-list-objects",
    "s3.ListObjectsV2",
    "list_objects_v2",
    over_s3(S3ObjectStore, lambda store: list(store.list_objects(INVENTORY_LOCATION))),
    S3_FAULTS,
)
S3_LIST_OBJECTS_SECOND_PAGE = replace(
    S3_LIST_OBJECTS, name="s3-list-objects-second-page", prelude=S3_FIRST_PAGE
)
S3_LIST_PREFIXES_SECOND_PAGE = Scenario(
    "s3-list-prefixes-second-page",
    "s3.ListObjectsV2",
    "list_objects_v2",
    over_s3(S3ObjectStore, lambda store: list(store.list_prefixes(INVENTORY_LOCATION))),
    S3_FAULTS,
    prelude=S3_FIRST_PAGE,
)
S3_HEAD_OBJECT = Scenario(
    "s3-head-object",
    "s3.HeadObject",
    "head_object",
    over_s3(S3ObjectStore, lambda store: store.head(SOURCE_VERSION)),
    S3_SOURCE_HEAD_FAULTS,
)
S3_READ_RANGE = Scenario(
    "s3-read-range",
    "s3.GetObject",
    "get_object",
    over_s3(
        S3ObjectStore,
        lambda store: store.open(SOURCE_VERSION).read_range(0, BODY_BYTES),
    ),
    S3_SOURCE_GET_FAULTS,
)
S3_ARCHIVE_PUT = Scenario(
    "s3-archive-put",
    "s3.PutObject",
    "put_object",
    over_s3(
        archive_over, lambda archive: archive.put("snapshots/change-1.json.gz", b"{}")
    ),
    S3_FAULTS,
)
S3_ARCHIVE_GET = Scenario(
    "s3-archive-get",
    "s3.GetObject",
    "get_object",
    over_s3(archive_over, lambda archive: archive.get(ARCHIVE_URI)),
    S3_FAULTS,
)

GLUE_GET_TABLE = Scenario(
    "glue-get-table",
    "glue.GetTable",
    "get_table",
    over_glue(GlueCatalog, lambda catalog: catalog.get_table(INVENTORY)),
    GLUE_FAULTS,
)
GLUE_CREATE_TABLE = Scenario(
    "glue-create-table",
    "glue.CreateTable",
    "create_table",
    over_glue(GlueCatalog, lambda catalog: catalog.create_table(new_table())),
    GLUE_FAULTS,
)
GLUE_UPDATE_SCHEMA = Scenario(
    "glue-update-schema",
    "glue.UpdateTable",
    "update_table",
    over_glue(
        GlueCatalog,
        lambda catalog: catalog.update_schema(inventory_table(), SCHEMA_WITH_QUANTITY),
    ),
    GLUE_FAULTS,
)
GLUE_RESTORE = Scenario(
    "glue-restore",
    "glue.UpdateTable",
    "update_table",
    over_glue(
        GlueCatalog,
        lambda catalog: catalog.restore(inventory_table(), SNAPSHOT_TEXT),
    ),
    GLUE_FAULTS,
)
GLUE_GET_PARTITIONS = Scenario(
    "glue-get-partitions",
    "glue.BatchGetPartition",
    "batch_get_partition",
    over_glue(
        GlueCatalog,
        lambda catalog: catalog.get_partitions(inventory_table(), [OCTOBER]),
    ),
    GLUE_FAULTS,
)
GLUE_LIST_PARTITIONS_SECOND_PAGE = Scenario(
    "glue-list-partitions-second-page",
    "glue.GetPartitions",
    "get_partitions",
    over_glue(
        GlueCatalog, lambda catalog: list(catalog.list_partitions(inventory_table()))
    ),
    GLUE_FAULTS,
    prelude=GLUE_FIRST_PARTITION_PAGE,
)
GLUE_CREATE_PARTITIONS = Scenario(
    "glue-create-partitions",
    "glue.BatchCreatePartition",
    "batch_create_partition",
    over_glue(
        GlueCatalog,
        lambda catalog: catalog.create_partitions(
            inventory_table(), [partition(OCTOBER)]
        ),
    ),
    GLUE_FAULTS,
)
GLUE_DELETE_PARTITIONS = Scenario(
    "glue-delete-partitions",
    "glue.BatchDeletePartition",
    "batch_delete_partition",
    over_glue(
        GlueCatalog,
        lambda catalog: catalog.delete_partitions(inventory_table(), [OCTOBER]),
    ),
    GLUE_FAULTS,
)
GLUE_LIST_VERSIONS_SECOND_PAGE = Scenario(
    "glue-list-versions-second-page",
    "glue.GetTableVersions",
    "get_table_versions",
    over_glue(
        GlueTableVersions, lambda versions: list(versions.list_versions(INVENTORY))
    ),
    GLUE_FAULTS,
    prelude=GLUE_FIRST_VERSION_PAGE,
)
GLUE_DELETE_VERSIONS = Scenario(
    "glue-delete-versions",
    "glue.BatchDeleteTableVersion",
    "batch_delete_table_version",
    over_glue(
        GlueTableVersions, lambda versions: versions.delete_versions(INVENTORY, ["1"])
    ),
    GLUE_FAULTS,
)

RECEIPT_CLAIM = Scenario(
    "receipt-claim",
    "dynamodb.UpdateItem",
    "update_item",
    over_table(receipt_store_over, lambda store: store.claim(VERSION, LEASE)),
    DYNAMO_FAULTS,
)
RECEIPT_STAGE = Scenario(
    "receipt-stage",
    "dynamodb.UpdateItem",
    "update_item",
    over_table(
        receipt_store_over, lambda store: store.stage(HELD_CLAIM, STAGED_ENVELOPES)
    ),
    DYNAMO_FAULTS,
)
RECEIPT_COMPLETE = Scenario(
    "receipt-complete",
    "dynamodb.UpdateItem",
    "update_item",
    over_table(
        receipt_store_over,
        lambda store: store.complete(
            HELD_CLAIM, Receipt(VERSION, ReceiptStatus.COMMITTED)
        ),
    ),
    DYNAMO_FAULTS,
    prelude=NOTHING_STORED,
)
RECEIPT_COMPLETE_READ = replace(
    RECEIPT_COMPLETE,
    name="receipt-complete-read",
    operation="dynamodb.GetItem",
    method="get_item",
    prelude=leave_unstubbed,
)
RECEIPT_RELEASE = Scenario(
    "receipt-release",
    "dynamodb.UpdateItem",
    "update_item",
    over_table(receipt_store_over, lambda store: store.release(HELD_CLAIM)),
    DYNAMO_FAULTS,
)
RECEIPT_REOPEN = Scenario(
    "receipt-reopen",
    "dynamodb.GetItem",
    "get_item",
    over_table(receipt_store_over, lambda store: store.reopen(VERSION)),
    DYNAMO_FAULTS,
)
RECEIPT_REOPEN_UPDATE = Scenario(
    "receipt-reopen-update",
    "dynamodb.UpdateItem",
    "update_item",
    over_table(receipt_store_over, lambda store: store.reopen(VERSION)),
    DYNAMO_FAULTS,
    prelude=stored_with_status("quarantined"),
)
RECEIPT_REOPEN_REWRITTEN_READ = Scenario(
    "receipt-reopen-rewritten-read",
    "dynamodb.GetItem",
    "get_item",
    over_table(
        receipt_store_over,
        lambda store: store.reopen_rewritten(VERSION, NEWER_EVIDENCE),
    ),
    DYNAMO_FAULTS,
)
RECEIPT_REOPEN_REWRITTEN_UPDATE = replace(
    RECEIPT_REOPEN_REWRITTEN_READ,
    name="receipt-reopen-rewritten-update",
    operation="dynamodb.UpdateItem",
    method="update_item",
    prelude=STORED_BEFORE_A_REWRITE,
)
RECEIPT_REOPEN_REWRITTEN_SETTLED_ELSEWHERE = replace(
    RECEIPT_REOPEN_REWRITTEN_UPDATE,
    name="receipt-reopen-rewritten-settled-elsewhere",
    aftermath=stored_with_status("processing"),
)
RECEIPT_REOPEN_REWRITTEN_LOST_EVERY_ROUND = replace(
    RECEIPT_REOPEN_REWRITTEN_UPDATE,
    name="receipt-reopen-rewritten-lost-every-round",
    prelude=rewritable_after(lost_rounds=2),
)
RECEIPTS_FOR_TABLE_SECOND_PAGE = Scenario(
    "receipts-for-table-second-page",
    "dynamodb.Query",
    "query",
    over_table(
        receipt_store_over,
        lambda store: list(
            store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)
        ),
    ),
    DYNAMO_FAULTS,
    prelude=DYNAMO_FIRST_PAGE,
)

STATE_REMEMBER_SCHEMA = Scenario(
    "state-remember-schema",
    "dynamodb.PutItem",
    "put_item",
    over_table(
        DynamoStateStore,
        lambda store: store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT),
    ),
    DYNAMO_FAULTS,
)
STATE_RECORD_CHANGE = Scenario(
    "state-record-change",
    "dynamodb.TransactWriteItems",
    "transact_write_items",
    over_table(DynamoStateStore, lambda store: store.record_change(change_record())),
    DYNAMO_FAULTS,
)
STATE_ADD_CHANGE = Scenario(
    "state-add-change",
    "dynamodb.TransactWriteItems",
    "transact_write_items",
    over_table(DynamoStateStore, lambda store: store.add_change(change_record())),
    DYNAMO_FAULTS,
)
STATE_SAVE_PARTITION = Scenario(
    "state-save-partition",
    "dynamodb.PutItem",
    "put_item",
    over_table(
        DynamoStateStore, lambda store: store.save_partition(registered_partition())
    ),
    DYNAMO_FAULTS,
)
STATE_REMEMBERED_SCHEMA = Scenario(
    "state-remembered-schema",
    "dynamodb.GetItem",
    "get_item",
    over_table(
        DynamoStateStore,
        lambda store: store.remembered_schema(INVENTORY, SCHEMA.fingerprint()),
    ),
    DYNAMO_FAULTS,
)
STATE_REMEMBERED_SCHEMA_RECORD = Scenario(
    "state-remembered-schema-record",
    "dynamodb.GetItem",
    "get_item",
    over_table(
        DynamoStateStore,
        lambda store: store.remembered_schema_record(INVENTORY, SCHEMA.fingerprint()),
    ),
    DYNAMO_FAULTS,
)
STATE_FIND_PARTITION = Scenario(
    "state-find-partition",
    "dynamodb.GetItem",
    "get_item",
    over_table(
        DynamoStateStore, lambda store: store.find_partition(INVENTORY, OCTOBER)
    ),
    DYNAMO_FAULTS,
)
STATE_FIND_CHANGE = Scenario(
    "state-find-change",
    "dynamodb.Query",
    "query",
    over_table(
        DynamoStateStore, lambda store: store.find_change(INVENTORY, "change-1")
    ),
    DYNAMO_FAULTS,
)
STATE_CHANGES_SECOND_PAGE = Scenario(
    "state-changes-second-page",
    "dynamodb.Query",
    "query",
    over_table(DynamoStateStore, lambda store: list(store.changes(INVENTORY))),
    DYNAMO_FAULTS,
    prelude=DYNAMO_FIRST_PAGE,
)
STATE_PARTITIONS_WITH_STATUS_SECOND_PAGE = Scenario(
    "state-partitions-with-status-second-page",
    "dynamodb.Query",
    "query",
    over_table(
        DynamoStateStore,
        lambda store: list(
            store.partitions_with_status(INVENTORY, PartitionStatus.REGISTERED)
        ),
    ),
    DYNAMO_FAULTS,
    prelude=DYNAMO_FIRST_PAGE,
)

SINK_PUBLISH = Scenario(
    "sink-publish",
    "eventbridge.PutEvents",
    "put_events",
    over_events(sink_over, lambda sink: sink.publish(SINK_ENVELOPES)),
    EVENTS_FAULTS,
)
SINK_PUBLISH_IN_THREE_REQUESTS = replace(
    SINK_PUBLISH,
    name="sink-publish-in-three-requests",
    wire=over_events(sink_over, lambda sink: sink.publish(SINK_BATCH)),
    prelude=accepting(EVENTBRIDGE_REQUEST_SIZE),
    aftermath=accepting(BATCH_BEYOND_ONE_REQUEST - 2 * EVENTBRIDGE_REQUEST_SIZE),
)

REPRESENTATIVES = [
    pytest.param(scenario, id=scenario.name)
    for scenario in (S3_LIST_OBJECTS, GLUE_GET_TABLE, STATE_SAVE_PARTITION)
]
EVERY_METHOD = [
    pytest.param(scenario, id=scenario.name)
    for scenario in (
        S3_HEAD_OBJECT,
        S3_READ_RANGE,
        S3_LIST_OBJECTS_SECOND_PAGE,
        S3_LIST_PREFIXES_SECOND_PAGE,
        S3_ARCHIVE_PUT,
        S3_ARCHIVE_GET,
        GLUE_GET_TABLE,
        GLUE_CREATE_TABLE,
        GLUE_UPDATE_SCHEMA,
        GLUE_RESTORE,
        GLUE_GET_PARTITIONS,
        GLUE_LIST_PARTITIONS_SECOND_PAGE,
        GLUE_CREATE_PARTITIONS,
        GLUE_DELETE_PARTITIONS,
        GLUE_LIST_VERSIONS_SECOND_PAGE,
        GLUE_DELETE_VERSIONS,
        RECEIPT_CLAIM,
        RECEIPT_STAGE,
        RECEIPT_COMPLETE,
        RECEIPT_COMPLETE_READ,
        RECEIPT_RELEASE,
        RECEIPT_REOPEN,
        RECEIPT_REOPEN_UPDATE,
        RECEIPT_REOPEN_REWRITTEN_READ,
        RECEIPT_REOPEN_REWRITTEN_UPDATE,
        RECEIPTS_FOR_TABLE_SECOND_PAGE,
        STATE_REMEMBER_SCHEMA,
        STATE_RECORD_CHANGE,
        STATE_ADD_CHANGE,
        STATE_SAVE_PARTITION,
        STATE_REMEMBERED_SCHEMA,
        STATE_REMEMBERED_SCHEMA_RECORD,
        STATE_FIND_PARTITION,
        STATE_FIND_CHANGE,
        STATE_CHANGES_SECOND_PAGE,
        STATE_PARTITIONS_WITH_STATUS_SECOND_PAGE,
    )
]

SERVER_SIDE_FAULTS = [
    pytest.param(Fault(code, status), id=f"{status}-{label}")
    for status in (500, 502, 503, 504, 429)
    for code, label in (("UnlistedFailure", "unlisted-code"), ("", "no-code"))
]
UNCLASSIFIED_FAULTS = [
    pytest.param(Fault("ValidationException", 400), id="validation-400"),
    pytest.param(Fault("ConflictException", 409), id="conflict-409"),
]
CONNECTION_FAILURES = (
    BotoFailure(partial(EndpointConnectionError, endpoint_url=ENDPOINT_URL)),
    BotoFailure(
        partial(ConnectTimeoutError, endpoint_url=ENDPOINT_URL, error="timed out")
    ),
    BotoFailure(
        partial(ReadTimeoutError, endpoint_url=ENDPOINT_URL, error="timed out")
    ),
    BotoFailure(partial(ConnectionClosedError, endpoint_url=ENDPOINT_URL)),
    BotoFailure(
        partial(SSLError, endpoint_url=ENDPOINT_URL, error=Exception("handshake"))
    ),
    BotoFailure(partial(ProxyConnectionError, proxy_url="http://proxy.internal")),
)
CREDENTIAL_FAILURES = (
    BotoFailure(NoCredentialsError),
    BotoFailure(
        partial(
            PartialCredentialsError, provider="env", cred_var="AWS_SECRET_ACCESS_KEY"
        )
    ),
    BotoFailure(
        partial(CredentialRetrievalError, provider="sso", error_msg="token expired")
    ),
)
BODY_FAILURES = (
    BotoFailure(
        partial(ReadTimeoutError, endpoint_url=ENDPOINT_URL, error="timed out")
    ),
    BotoFailure(partial(ResponseStreamingError, error="connection reset")),
    BotoFailure(
        partial(IncompleteReadError, actual_bytes=2, expected_bytes=BODY_BYTES)
    ),
    BotoFailure(partial(ConnectionClosedError, endpoint_url=ENDPOINT_URL)),
)
CONNECTION_FAILURE_CASES = [
    pytest.param(failure, id=failure.name) for failure in CONNECTION_FAILURES
]
CREDENTIAL_FAILURE_CASES = [
    pytest.param(failure, id=failure.name) for failure in CREDENTIAL_FAILURES
]
BODY_FAILURE_CASES = [
    pytest.param(failure, id=failure.name) for failure in BODY_FAILURES
]
BODY_READING_SCENARIOS = [
    pytest.param(scenario, id=scenario.name)
    for scenario in (S3_READ_RANGE, S3_ARCHIVE_GET)
]
FORBIDDEN_SOURCE_READS = [
    pytest.param(S3_HEAD_OBJECT, FORBIDDEN, id="head-access-denied"),
    pytest.param(S3_HEAD_OBJECT, FORBIDDEN_WITHOUT_A_CODE, id="head-without-a-code"),
    pytest.param(S3_READ_RANGE, FORBIDDEN, id="read-range-access-denied"),
]
RAISED_MODELLED_OUTCOMES = [
    pytest.param(
        RECEIPT_STAGE, CONDITION_FAILED, ReceiptFenced, id="receipt-stage-is-fenced"
    ),
    pytest.param(
        RECEIPT_COMPLETE,
        CONDITION_FAILED,
        ReceiptFenced,
        id="receipt-complete-is-fenced",
    ),
    pytest.param(
        RECEIPT_RELEASE,
        CONDITION_FAILED,
        ReceiptFenced,
        id="receipt-release-is-fenced",
    ),
    pytest.param(
        GLUE_CREATE_TABLE,
        ALREADY_EXISTS,
        CatalogConflict,
        id="glue-create-table-already-exists",
    ),
    pytest.param(
        GLUE_UPDATE_SCHEMA,
        CONCURRENT_MODIFICATION,
        CatalogConflict,
        id="glue-update-schema-concurrent-modification",
    ),
    pytest.param(
        GLUE_UPDATE_SCHEMA,
        ENTITY_NOT_FOUND,
        CatalogConflict,
        id="glue-update-schema-entity-not-found",
    ),
    pytest.param(
        GLUE_RESTORE,
        CONCURRENT_MODIFICATION,
        CatalogConflict,
        id="glue-restore-concurrent-modification",
    ),
    pytest.param(
        GLUE_RESTORE,
        ENTITY_NOT_FOUND,
        CatalogConflict,
        id="glue-restore-entity-not-found",
    ),
    pytest.param(
        GLUE_CREATE_PARTITIONS,
        ENTITY_NOT_FOUND,
        CatalogConflict,
        id="glue-create-partitions-entity-not-found",
    ),
    pytest.param(
        S3_HEAD_OBJECT,
        PRECONDITION_FAILED,
        ObjectGenerationChanged,
        id="s3-head-precondition-failed",
    ),
    pytest.param(
        S3_READ_RANGE,
        PRECONDITION_FAILED,
        ObjectGenerationChanged,
        id="s3-read-range-precondition-failed",
    ),
    pytest.param(
        S3_HEAD_OBJECT,
        BARE_NOT_FOUND,
        ObjectGenerationChanged,
        id="s3-head-not-found",
    ),
    pytest.param(
        S3_READ_RANGE,
        NO_SUCH_KEY,
        ObjectGenerationChanged,
        id="s3-read-range-no-such-key",
    ),
    pytest.param(
        S3_ARCHIVE_GET,
        NO_SUCH_KEY,
        ArchivedObjectNotFound,
        id="s3-archive-get-no-such-key",
    ),
    pytest.param(
        S3_ARCHIVE_GET,
        NO_SUCH_BUCKET,
        ArchiveUnavailable,
        id="s3-archive-get-no-such-bucket",
    ),
    pytest.param(
        S3_ARCHIVE_PUT,
        NO_SUCH_BUCKET,
        ArchiveUnavailable,
        id="s3-archive-put-no-such-bucket",
    ),
]
RETURNED_MODELLED_OUTCOMES = [
    pytest.param(
        RECEIPT_CLAIM,
        refused_with(
            expired_claim_item(status="processing", leaseUntil=LIVE_LEASE_END)
        ),
        Claim.busy(VERSION),
        id="receipt-claim-is-busy",
    ),
    pytest.param(
        RECEIPT_CLAIM,
        refused_with(finalized_item(ReceiptStatus.COMMITTED)),
        Claim.finalized(
            VERSION, final_receipt=stamped_receipt(ReceiptStatus.COMMITTED)
        ),
        id="receipt-claim-is-finalized",
    ),
    pytest.param(
        RECEIPT_REOPEN_UPDATE,
        CONDITION_FAILED,
        False,
        id="receipt-reopen-is-refused",
    ),
    pytest.param(
        RECEIPT_REOPEN_REWRITTEN_SETTLED_ELSEWHERE,
        CONDITION_FAILED,
        False,
        id="receipt-reopen-rewritten-is-settled-elsewhere",
    ),
    pytest.param(
        STATE_REMEMBER_SCHEMA,
        CONDITION_FAILED,
        None,
        id="state-remember-schema-keeps-the-first",
    ),
    pytest.param(GLUE_GET_TABLE, ENTITY_NOT_FOUND, None, id="glue-get-table-is-none"),
    pytest.param(
        GLUE_GET_PARTITIONS, ENTITY_NOT_FOUND, {}, id="glue-get-partitions-is-empty"
    ),
    pytest.param(
        GLUE_LIST_PARTITIONS_SECOND_PAGE,
        ENTITY_NOT_FOUND,
        [],
        id="glue-list-partitions-ends",
    ),
    pytest.param(
        GLUE_DELETE_PARTITIONS,
        ENTITY_NOT_FOUND,
        None,
        id="glue-delete-partitions-is-ignored",
    ),
    pytest.param(
        GLUE_LIST_VERSIONS_SECOND_PAGE,
        ENTITY_NOT_FOUND,
        [],
        id="glue-list-versions-ends",
    ),
    pytest.param(
        GLUE_DELETE_VERSIONS,
        ENTITY_NOT_FOUND,
        None,
        id="glue-delete-versions-is-ignored",
    ),
    pytest.param(
        STATE_ADD_CHANGE,
        cancelled_by("ConditionalCheckFailed", "ConditionalCheckFailed"),
        False,
        id="state-add-change-refused-on-both-puts",
    ),
    pytest.param(
        STATE_ADD_CHANGE,
        cancelled_by("None", "ConditionalCheckFailed"),
        False,
        id="state-add-change-refused-on-the-guard",
    ),
    pytest.param(
        STATE_ADD_CHANGE,
        cancelled_by("TransactionConflict", "ConditionalCheckFailed"),
        False,
        id="state-add-change-refused-beside-a-conflict",
    ),
]
RETRYABLE_CANCELLATIONS = [
    pytest.param(
        cancelled_by("TransactionConflict", "None"),
        "TransactionConflict",
        id="conflict-on-the-change",
    ),
    pytest.param(
        cancelled_by("TransactionConflict", "TransactionConflict"),
        "TransactionConflict",
        id="conflict-on-both",
    ),
    pytest.param(
        cancelled_by("None", "ThrottlingError"),
        "ThrottlingError",
        id="throttled-on-the-guard",
    ),
]
UNCLASSIFIED_CANCELLATIONS = [
    pytest.param(
        cancelled_by("ValidationError", "None"), id="validation-error-on-the-change"
    ),
    pytest.param(
        cancelled_by("ValidationError", "ValidationError"),
        id="validation-error-on-both",
    ),
]
CHANGE_WRITES = [
    pytest.param(scenario, id=scenario.name)
    for scenario in (STATE_ADD_CHANGE, STATE_RECORD_CHANGE)
]


class RaiseFailure:
    def __init__(self, failure: BotoCoreError) -> None:
        self._failure = failure

    def __call__(self, **_: object) -> NoReturn:
        raise self._failure


class FailingStream(BytesIO):
    def __init__(self, failure: BotoCoreError) -> None:
        super().__init__()
        self._failure = failure

    def read(self, size: int | None = -1, /) -> NoReturn:
        raise self._failure


@contextmanager
def failing(
    scenario: Scenario, session: boto3.Session, failure: Failure
) -> Iterator[Callable[[], object]]:
    if isinstance(failure, BotoCoreError):
        wiring = scenario.wire(session, SINGLE_ATTEMPT)
        wiring.client.meta.events.register("before-send.*.*", RaiseFailure(failure))
        yield wiring.call

        return
    wiring = scenario.wire(session, client_config())
    with Stubber(wiring.client) as stubber:
        scenario.prelude(stubber)
        stubber.add_client_error(
            scenario.method,
            service_error_code=failure.code,
            http_status_code=failure.status,
            modeled_fields=failure.modeled_fields,
        )
        scenario.aftermath(stubber)
        yield wiring.call
        stubber.assert_no_pending_responses()


def raised_by[Raised: Exception](
    scenario: Scenario,
    session: boto3.Session,
    failure: Failure,
    error_class: type[Raised],
) -> Raised:
    with (
        failing(scenario, session, failure) as invoke,
        pytest.raises(error_class) as raised,
    ):
        invoke()

    return raised.value


def outcome_of(scenario: Scenario, session: boto3.Session, failure: Failure) -> object:
    with failing(scenario, session, failure) as invoke:
        return invoke()


def raised_reading_body[Raised: Exception](
    scenario: Scenario,
    session: boto3.Session,
    failure: BotoCoreError,
    error_class: type[Raised],
) -> Raised:
    wiring = scenario.wire(session, client_config())
    with Stubber(wiring.client) as stubber:
        stubber.add_response(
            scenario.method,
            {"Body": StreamingBody(FailingStream(failure), BODY_BYTES)},
        )
        with pytest.raises(error_class) as raised:
            wiring.call()
        stubber.assert_no_pending_responses()

    return raised.value


def assert_reported(
    classified: TransientError | OperatorActionRequired,
    operation: str,
    error_code: str,
) -> None:
    assert classified.operation == operation
    assert classified.error_code == error_code


class TestClientErrorsAtTheBoundary:
    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", REPRESENTATIVES)
    @pytest.mark.parametrize("code", TRANSIENT_CODES)
    def test_a_transient_code_is_raised_as_a_transient_error(
        self, aws_session: boto3.Session, scenario: Scenario, code: str
    ) -> None:
        classified = raised_by(scenario, aws_session, Fault(code, 400), TransientError)

        assert_reported(classified, scenario.operation, code)

    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", REPRESENTATIVES)
    @pytest.mark.parametrize("fault", SERVER_SIDE_FAULTS)
    def test_a_server_side_status_is_raised_as_a_transient_error(
        self, aws_session: boto3.Session, scenario: Scenario, fault: Fault
    ) -> None:
        classified = raised_by(scenario, aws_session, fault, TransientError)

        assert_reported(classified, scenario.operation, fault.reported_code)

    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", REPRESENTATIVES)
    @pytest.mark.parametrize("code", OPERATOR_CODES)
    def test_an_operator_code_is_raised_as_an_operator_action_required(
        self, aws_session: boto3.Session, scenario: Scenario, code: str
    ) -> None:
        classified = raised_by(
            scenario, aws_session, Fault(code, 400), OperatorActionRequired
        )

        assert_reported(classified, scenario.operation, code)


class TestBotoCoreFailuresAtTheBoundary:
    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", REPRESENTATIVES)
    @pytest.mark.parametrize("raising", CONNECTION_FAILURE_CASES)
    def test_a_connection_failure_is_raised_as_a_transient_error(
        self, aws_session: boto3.Session, scenario: Scenario, raising: BotoFailure
    ) -> None:
        failure = raising.build()

        classified = raised_by(scenario, aws_session, failure, TransientError)

        assert_reported(classified, scenario.operation, raising.name)
        assert classified.__cause__ is failure

    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", REPRESENTATIVES)
    @pytest.mark.parametrize("raising", CREDENTIAL_FAILURE_CASES)
    def test_a_credential_failure_is_raised_as_an_operator_action_required(
        self, aws_session: boto3.Session, scenario: Scenario, raising: BotoFailure
    ) -> None:
        failure = raising.build()

        classified = raised_by(scenario, aws_session, failure, OperatorActionRequired)

        assert_reported(classified, scenario.operation, raising.name)
        assert classified.__cause__ is failure


class TestEveryAdapterMethodClassifiesItsFailures:
    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", EVERY_METHOD)
    def test_a_transient_failure_is_raised_as_a_transient_error(
        self, aws_session: boto3.Session, scenario: Scenario
    ) -> None:
        fault = scenario.faults.transient

        classified = raised_by(scenario, aws_session, fault, TransientError)

        assert_reported(classified, scenario.operation, fault.reported_code)

    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", EVERY_METHOD)
    def test_an_operator_failure_is_raised_as_an_operator_action_required(
        self, aws_session: boto3.Session, scenario: Scenario
    ) -> None:
        fault = scenario.faults.operator

        classified = raised_by(scenario, aws_session, fault, OperatorActionRequired)

        assert_reported(classified, scenario.operation, fault.reported_code)


class TestTransactionCancellationsAtTheBoundary:
    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", CHANGE_WRITES)
    @pytest.mark.parametrize(("fault", "expected_code"), RETRYABLE_CANCELLATIONS)
    def test_a_retryable_cancellation_is_raised_as_a_transient_error(
        self,
        aws_session: boto3.Session,
        scenario: Scenario,
        fault: Fault,
        expected_code: str,
    ) -> None:
        classified = raised_by(scenario, aws_session, fault, TransientError)

        assert_reported(classified, "dynamodb.TransactWriteItems", expected_code)


class TestS3SourceObjectsForbidden:
    @S3_FORBIDDEN_HELD
    @pytest.mark.parametrize(("scenario", "fault"), FORBIDDEN_SOURCE_READS)
    def test_a_forbidden_read_is_raised_as_an_operator_action_required(
        self, aws_session: boto3.Session, scenario: Scenario, fault: Fault
    ) -> None:
        classified = raised_by(scenario, aws_session, fault, OperatorActionRequired)

        assert_reported(classified, scenario.operation, fault.reported_code)


class TestS3BodyStreamFailures:
    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("scenario", BODY_READING_SCENARIOS)
    @pytest.mark.parametrize("raising", BODY_FAILURE_CASES)
    def test_a_failure_reading_the_body_is_raised_as_a_transient_error(
        self, aws_session: boto3.Session, scenario: Scenario, raising: BotoFailure
    ) -> None:
        failure = raising.build()

        classified = raised_reading_body(scenario, aws_session, failure, TransientError)

        assert_reported(classified, "s3.GetObject", raising.name)
        assert classified.__cause__ is failure


class TestEventBridgeSinkErrorBoundary:
    @pytest.mark.parametrize("code", TRANSIENT_CODES)
    def test_a_transient_code_fails_every_entry_of_the_request(
        self, aws_session: boto3.Session, code: str
    ) -> None:
        result = outcome_of(SINK_PUBLISH, aws_session, Fault(code, 400))

        assert result == ALL_SINK_ENTRIES_FAILED

    @pytest.mark.parametrize("fault", SERVER_SIDE_FAULTS)
    def test_a_server_side_status_fails_every_entry_of_the_request(
        self, aws_session: boto3.Session, fault: Fault
    ) -> None:
        result = outcome_of(SINK_PUBLISH, aws_session, fault)

        assert result == ALL_SINK_ENTRIES_FAILED

    @pytest.mark.parametrize("raising", CONNECTION_FAILURE_CASES)
    def test_a_connection_failure_fails_every_entry_of_the_request(
        self, aws_session: boto3.Session, raising: BotoFailure
    ) -> None:
        result = outcome_of(SINK_PUBLISH, aws_session, raising.build())

        assert result == ALL_SINK_ENTRIES_FAILED

    @pytest.mark.parametrize("fault", UNCLASSIFIED_FAULTS)
    def test_an_unclassified_failure_fails_every_entry_of_the_request(
        self, aws_session: boto3.Session, fault: Fault
    ) -> None:
        result = outcome_of(SINK_PUBLISH, aws_session, fault)

        assert result == ALL_SINK_ENTRIES_FAILED

    def test_a_failed_request_reports_only_its_own_entries(
        self, aws_session: boto3.Session
    ) -> None:
        result = outcome_of(
            SINK_PUBLISH_IN_THREE_REQUESTS, aws_session, EVENTS_FAULTS.transient
        )

        assert result == PublishResult(frozenset(ids_of(SINK_SECOND_REQUEST)))

    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("code", OPERATOR_CODES)
    def test_an_operator_code_is_raised_as_an_operator_action_required(
        self, aws_session: boto3.Session, code: str
    ) -> None:
        classified = raised_by(
            SINK_PUBLISH, aws_session, Fault(code, 400), OperatorActionRequired
        )

        assert_reported(classified, SINK_PUBLISH.operation, code)

    @ERROR_CLASSES_HELD
    @pytest.mark.parametrize("raising", CREDENTIAL_FAILURE_CASES)
    def test_a_credential_failure_is_raised_as_an_operator_action_required(
        self, aws_session: boto3.Session, raising: BotoFailure
    ) -> None:
        failure = raising.build()

        classified = raised_by(
            SINK_PUBLISH, aws_session, failure, OperatorActionRequired
        )

        assert_reported(classified, SINK_PUBLISH.operation, raising.name)
        assert classified.__cause__ is failure


class TestUnclassifiedFailuresStayClientErrors:
    @pytest.mark.parametrize("scenario", REPRESENTATIVES)
    @pytest.mark.parametrize("fault", UNCLASSIFIED_FAULTS)
    def test_an_unclassified_code_is_raised_as_the_client_error(
        self, aws_session: boto3.Session, scenario: Scenario, fault: Fault
    ) -> None:
        error = raised_by(scenario, aws_session, fault, ClientError)

        assert error.response["Error"]["Code"] == fault.code

    @pytest.mark.parametrize("fault", UNCLASSIFIED_CANCELLATIONS)
    def test_a_cancellation_without_a_failed_condition_is_raised_as_the_client_error(
        self, aws_session: boto3.Session, fault: Fault
    ) -> None:
        error = raised_by(STATE_ADD_CHANGE, aws_session, fault, ClientError)

        assert error.response["Error"]["Code"] == fault.code


class TestModelledOutcomesStayUnchanged:
    @pytest.mark.parametrize(
        ("scenario", "fault", "expected_error"), RAISED_MODELLED_OUTCOMES
    )
    def test_a_modelled_failure_is_raised_as_its_own_error(
        self,
        aws_session: boto3.Session,
        scenario: Scenario,
        fault: Fault,
        expected_error: type[Exception],
    ) -> None:
        with pytest.raises(expected_error):
            outcome_of(scenario, aws_session, fault)

    @pytest.mark.parametrize(
        ("scenario", "fault", "expected"), RETURNED_MODELLED_OUTCOMES
    )
    def test_a_modelled_failure_is_returned_as_its_own_outcome(
        self,
        aws_session: boto3.Session,
        scenario: Scenario,
        fault: Fault,
        expected: object,
    ) -> None:
        assert outcome_of(scenario, aws_session, fault) == expected

    def test_a_rewrite_lost_on_every_attempt_is_raised_as_a_transient_error(
        self, aws_session: boto3.Session
    ) -> None:
        classified = raised_by(
            RECEIPT_REOPEN_REWRITTEN_LOST_EVERY_ROUND,
            aws_session,
            CONDITION_FAILED,
            TransientError,
        )

        assert_reported(classified, "dynamodb.UpdateItem", CONDITION_FAILED.code)
