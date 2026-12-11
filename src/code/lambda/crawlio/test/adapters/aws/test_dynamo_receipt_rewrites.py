import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.model import OperationModel
from botocore.stub import Stubber
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.identity import ObjectVersion, Sequencer, WriteEvidence
from crawlio.domain.state import (
    Claim,
    ClaimStatus,
    Receipt,
    ReceiptStatus,
    StateError,
)
from crawlio.ports.errors import TransientError
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table
from mypy_boto3_dynamodb.type_defs import TableAttributeValueTypeDef

from ...contracts.receipt_store_contract import (
    DESCRIBED_CHECKSUMMED_VERSION,
    DESCRIBED_VERSION,
    EXACT_COUNT,
    FINAL_STATUSES,
    FINGERPRINT,
    FRACTIONAL_LAST_MODIFIED,
    GIVEN_WRITE_ORDINALS,
    INVENTORY,
    KEY,
    LEASE,
    NEW_YORK,
    NEWER_EVIDENCE,
    NEWER_EVIDENCE_SHAPES,
    NEWER_LAST_MODIFIED,
    NEWER_PAIR,
    NEWER_SEQUENCER,
    NEWEST_EVIDENCE,
    NEWEST_LAST_MODIFIED,
    NEWEST_PAIR,
    NEWEST_SEQUENCER,
    NO_EVIDENCE,
    OLDER_LAST_MODIFIED,
    OLDER_PAIR,
    ONE_MICROSECOND,
    PARTITION,
    REWRITABLE_VERSIONS,
    SEQUENCED_VERSION,
    SEQUENCED_VERSIONED_VERSION,
    STAGED_ENVELOPES,
    START,
    STORED_LAST_MODIFIED,
    STORED_PAIR,
    STORED_SEQUENCER,
    VERSION,
    VERSIONED_CHECKSUMMED_VERSION,
    VERSIONED_VERSION,
    EvidencePair,
    acquired_claim,
    claim_after_rewrite,
    complete_after_rewrite,
    complete_as_a_stale_redelivery,
    complete_rewritable,
    final_receipt_of,
    finalize_object,
    hold_lease,
    intended_receipt_of,
    let_lease_expire,
    receipt_after_rewrite,
    receipt_with_every_detail,
    receipt_with_evidence,
    rewritable_receipt,
    rewrite,
    token_of,
    version_numbered,
)
from .test_dynamo_receipt_store import (
    CONDITION_FAILED,
    EPOCH,
    OTHER_HOLDER_TOKEN,
    THROTTLING,
    RawItem,
    RecordedRequest,
    StoredItem,
    claimed_object_of,
    create_objects_table,
    expired_claim_item,
    item_key,
    listed_item,
    location_of,
    milliseconds_since_epoch,
    operations_of,
    raw_item,
    stored_items,
    wire,
)

UPDATE_ITEM = "UpdateItem"
GET_ITEM = "GetItem"
CLAIMED_OBJECT = "claimedObject"
INTENDED_RECEIPT = "intendedReceipt"
WRITE_SEQUENCER = "writeSequencer"
WRITE_LAST_MODIFIED = "writeLastModified"
WRITE_ORDINAL = "writeOrdinal"
LAST_MODIFIED = "lastModified"
WRITE_ATTRIBUTES = (WRITE_SEQUENCER, WRITE_LAST_MODIFIED, WRITE_ORDINAL)
TABLE_AND_INDEX = ("table", "gsi1pk", "gsi1sk")
REMOVED_FROM_A_FINAL_ITEM = (
    "expiresAt",
    "updatedAt",
    "partition",
    "partitionKeys",
    "partitionTable",
    "fingerprint",
    "recordCount",
    "recordCountQuality",
    *TABLE_AND_INDEX,
)
NAME_PLACEHOLDER = re.compile(r"#\w+")
VALUE_PLACEHOLDER = re.compile(r":\w+")
UPDATE_CLAUSE_KEYWORD = re.compile(r"\b(SET|REMOVE|ADD)\b")
REWRITE_ATTEMPTS = 3
STORED_SEQUENCER_TEXT = "0" * 14 + "0055AED6DCD90281E5"
NEWER_SEQUENCER_TEXT = "0" * 14 + "0055AED6DCD90281E6"
NEWEST_SEQUENCER_TEXT = NEWEST_SEQUENCER.value
CLAIMED_VERSION: dict[str, TableAttributeValueTypeDef] = {
    "bucket": KEY.bucket,
    "key": KEY.key,
    "size": 1024,
    "etag": "etag-1",
}


def epoch_seconds_of(moment: datetime) -> Decimal:
    return Decimal((moment - EPOCH) // ONE_MICROSECOND).scaleb(-6)


STORED_SECONDS = epoch_seconds_of(STORED_LAST_MODIFIED)
NEWER_SECONDS = epoch_seconds_of(NEWER_LAST_MODIFIED)
STORED_EVIDENCE = WriteEvidence(STORED_SEQUENCER, STORED_LAST_MODIFIED)
UNREPRESENTABLE_NUMBERS = [
    pytest.param("1E+1000000", id="a-huge-positive-exponent"),
    pytest.param("-1E+1000000", id="a-huge-negative-number"),
]
LIVE_CLAIM_ITEM = expired_claim_item(leaseUntil=milliseconds_since_epoch(START + LEASE))


def version_last_modified_as(number: str) -> dict[str, object]:
    return {LAST_MODIFIED: {"N": number}}


def write_last_modified_as(number: str) -> dict[str, object]:
    return {WRITE_LAST_MODIFIED: {"N": number}}


def claimed_last_modified_as(number: str) -> dict[str, object]:
    claimed = {**wire(CLAIMED_VERSION), LAST_MODIFIED: {"N": number}}

    return {CLAIMED_OBJECT: {"M": claimed}}


UNREPRESENTABLE_LAST_MODIFIED = [
    pytest.param(
        listed_item(0), version_numbered(0), version_last_modified_as, id="version"
    ),
    pytest.param(
        listed_item(0), version_numbered(0), write_last_modified_as, id="write"
    ),
    pytest.param(LIVE_CLAIM_ITEM, VERSION, claimed_last_modified_as, id="claimed"),
]
UNREPRESENTABLE_ATTRIBUTES = [
    pytest.param(version_last_modified_as, id="version-last-modified"),
    pytest.param(write_last_modified_as, id="write-last-modified"),
    pytest.param(claimed_last_modified_as, id="claimed-object-last-modified"),
]
COMPLETED_EVIDENCE = [
    pytest.param(
        STORED_SEQUENCER,
        STORED_LAST_MODIFIED,
        STORED_SEQUENCER_TEXT,
        STORED_SECONDS,
        id="a-sequencer-and-a-last-modified",
    ),
    pytest.param(
        STORED_SEQUENCER, None, STORED_SEQUENCER_TEXT, None, id="a-sequencer-alone"
    ),
    pytest.param(
        None, STORED_LAST_MODIFIED, None, STORED_SECONDS, id="a-last-modified-alone"
    ),
    pytest.param(None, None, None, None, id="no-evidence"),
]
MERGED_EVIDENCE = [
    pytest.param(
        STORED_PAIR,
        (NEWER_SEQUENCER, None),
        (NEWER_SEQUENCER, None),
        id="a-newer-sequencer-alone-replaces-the-mark-and-drops-the-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        (None, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="a-later-last-modified-alone-replaces-the-mark-and-drops-the-sequencer",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        (None, NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, None),
        id="a-last-modified-alone-is-incomparable-with-a-sequencer-alone",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        (None, STORED_LAST_MODIFIED),
        id="a-sequencer-alone-is-incomparable-with-a-last-modified-alone",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        STORED_PAIR,
        STORED_PAIR,
        id="the-same-sequencer-fills-the-missing-last-modified",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        STORED_PAIR,
        (None, STORED_LAST_MODIFIED),
        id="the-same-moment-never-gives-a-last-modified-alone-a-sequencer",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="a-later-moment-replaces-a-last-modified-alone-without-its-sequencer",
    ),
    pytest.param(NO_EVIDENCE, NEWER_PAIR, NEWER_PAIR, id="evidence-after-none"),
    pytest.param(NO_EVIDENCE, NO_EVIDENCE, NO_EVIDENCE, id="none-after-none"),
]
REWRITES_BY_A_NEWER_WRITE = [
    pytest.param(NEWER_EVIDENCE, NEWER_PAIR, id="a-sequencer-and-a-last-modified"),
    pytest.param(
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        id="a-newer-sequencer-alone-drops-the-last-modified",
    ),
    pytest.param(
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="a-later-last-modified-alone-drops-the-sequencer",
    ),
    pytest.param(
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        (NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="a-newer-sequencer-with-an-earlier-last-modified-keeps-no-held-time",
    ),
]
COMPLETIONS_RECORDING_A_MARK = [
    pytest.param(STORED_PAIR, NEWER_PAIR, NEWER_PAIR, id="a-newer-write"),
    pytest.param(
        STORED_PAIR,
        (NEWER_SEQUENCER, None),
        (NEWER_SEQUENCER, None),
        id="a-newer-sequencer-alone-removes-the-write-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        (None, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="a-later-last-modified-alone-removes-the-write-sequencer",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        (None, NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, None),
        id="an-incomparable-last-modified-leaves-the-write-last-modified-removed",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        (None, STORED_LAST_MODIFIED),
        id="an-incomparable-sequencer-leaves-the-write-sequencer-removed",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        NEWER_PAIR,
        (None, NEWER_LAST_MODIFIED),
        id="a-last-modified-alone-never-gains-a-sequencer-so-it-stays-removed",
    ),
    pytest.param(
        NO_EVIDENCE, NO_EVIDENCE, NO_EVIDENCE, id="no-evidence-removes-both-fields"
    ),
]
REWRITES_OF_A_MARKED_GENERATION = [
    pytest.param(
        (STORED_SEQUENCER, None),
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        id="a-newer-sequencer-over-a-sequencer-alone",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        NEWER_EVIDENCE,
        NEWER_PAIR,
        id="a-newer-write-over-a-sequencer-alone-adds-its-last-modified",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="a-later-last-modified-over-a-last-modified-alone",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        NEWER_EVIDENCE,
        (None, NEWER_LAST_MODIFIED),
        id="a-later-write-over-a-last-modified-alone-never-adds-its-sequencer",
    ),
]
STORED_MARKS = [
    pytest.param(STORED_PAIR, id="a-sequencer-and-a-last-modified"),
    pytest.param((STORED_SEQUENCER, None), id="a-sequencer-alone"),
    pytest.param((None, STORED_LAST_MODIFIED), id="a-last-modified-alone"),
    pytest.param(NO_EVIDENCE, id="no-evidence"),
]
INTENDED_COMPLETION_MOMENTS = [
    pytest.param(None, id="no-completion-moment"),
    pytest.param(
        datetime(2026, 1, 15, 7, 34, 56, 789012, tzinfo=NEW_YORK),
        id="a-fractional-moment-in-new-york",
    ),
    pytest.param(
        datetime(2026, 1, 15, 12, 34, 56, 1, tzinfo=UTC), id="a-microsecond-in-utc"
    ),
]
INTENDED_EVIDENCE = [
    pytest.param(
        STORED_SEQUENCER,
        STORED_LAST_MODIFIED,
        STORED_SEQUENCER_TEXT,
        STORED_SECONDS,
        id="a-sequencer-and-a-last-modified",
    ),
    pytest.param(
        STORED_SEQUENCER, None, STORED_SEQUENCER_TEXT, None, id="a-sequencer-alone"
    ),
    pytest.param(
        None, STORED_LAST_MODIFIED, None, STORED_SECONDS, id="a-last-modified-alone"
    ),
]
SEQUENCER_SPELLINGS = [
    pytest.param("f", "0" * 31 + "F", id="one-lowercase-digit"),
    pytest.param(
        "0055aed6dcd90281e5", STORED_SEQUENCER_TEXT, id="lowercase-without-padding"
    ),
    pytest.param("f" * 32, "F" * 32, id="the-widest-sequencer"),
    pytest.param("10", "0" * 30 + "10", id="two-digits"),
    pytest.param("0", "0" * 32, id="the-smallest-sequencer"),
]
MOMENTS = [
    pytest.param(STORED_LAST_MODIFIED, id="a-whole-second"),
    pytest.param(FRACTIONAL_LAST_MODIFIED, id="a-fractional-second"),
    pytest.param(
        STORED_LAST_MODIFIED + ONE_MICROSECOND,
        id="a-microsecond-after-a-whole-second",
    ),
    pytest.param(
        STORED_LAST_MODIFIED - ONE_MICROSECOND,
        id="a-microsecond-before-a-whole-second",
    ),
    pytest.param(
        STORED_LAST_MODIFIED.replace(microsecond=999999),
        id="the-last-microsecond-of-a-second",
    ),
    pytest.param(EPOCH, id="the-epoch"),
    pytest.param(EPOCH - ONE_MICROSECOND, id="a-microsecond-before-the-epoch"),
    pytest.param(datetime(1, 1, 1, tzinfo=UTC), id="the-first-moment-of-year-1"),
    pytest.param(datetime.max.replace(tzinfo=UTC), id="the-last-moment-of-year-9999"),
    pytest.param(
        datetime(2026, 1, 15, 7, 0, 0, 500000, tzinfo=NEW_YORK), id="another-zone"
    ),
]
BOUNDARY_MOMENTS = [
    pytest.param(
        datetime(9999, 12, 31, 23, 59, 59, 999998, tzinfo=UTC),
        id="a-microsecond-short-of-the-end-of-year-9999",
    ),
    pytest.param(EPOCH - timedelta(seconds=1), id="a-second-before-the-epoch"),
    pytest.param(datetime(1, 1, 2, tzinfo=UTC), id="the-start-of-year-1"),
]
MOMENT_STEPS = [
    pytest.param(ONE_MICROSECOND, True, id="a-microsecond-later"),
    pytest.param(timedelta(0), False, id="the-same-moment"),
    pytest.param(-ONE_MICROSECOND, False, id="a-microsecond-earlier"),
]
STEPS_OF_VERSION_LAST_MODIFIED = [
    pytest.param(DESCRIBED_VERSION, VERSION, None, id="dropped"),
    pytest.param(VERSION, DESCRIBED_VERSION, STORED_SECONDS, id="added"),
    pytest.param(
        DESCRIBED_VERSION,
        replace(DESCRIBED_VERSION, last_modified=NEWER_LAST_MODIFIED),
        NEWER_SECONDS,
        id="replaced",
    ),
]
TENTH_OF_A_MICROSECOND_OFF = Decimal("1768474800.0000001")
BEYOND_28_DIGITS_OFF = Decimal("1768474800.000000000000000000001")
CORRUPT_WRITE_EVIDENCE = [
    pytest.param(listed_item(writeSequencer=7), id="sequencer-that-is-not-text"),
    pytest.param(listed_item(writeSequencer="not-hex"), id="sequencer-that-is-not-hex"),
    pytest.param(listed_item(writeSequencer=" "), id="sequencer-blank"),
    pytest.param(listed_item(writeSequencer=None), id="sequencer-stored-as-null"),
    pytest.param(
        listed_item(writeLastModified=None), id="last-modified-stored-as-null"
    ),
    pytest.param(
        listed_item(writeSequencer="1" * 33), id="sequencer-wider-than-32-digits"
    ),
    pytest.param(
        listed_item(writeLastModified="yesterday"), id="last-modified-as-text"
    ),
    pytest.param(listed_item(writeLastModified=True), id="last-modified-as-boolean"),
    pytest.param(listed_item(writeLastModified=[]), id="last-modified-as-list"),
    pytest.param(
        listed_item(writeLastModified=Decimal("253402300800")),
        id="last-modified-after-year-9999",
    ),
    pytest.param(
        listed_item(writeLastModified=Decimal("-62135596801")),
        id="last-modified-before-year-1",
    ),
    pytest.param(
        listed_item(writeLastModified=Decimal("1E+30")),
        id="last-modified-beyond-any-calendar",
    ),
    pytest.param(
        listed_item(writeLastModified=TENTH_OF_A_MICROSECOND_OFF),
        id="last-modified-a-tenth-of-a-microsecond-off",
    ),
    pytest.param(
        listed_item(writeLastModified=BEYOND_28_DIGITS_OFF),
        id="last-modified-off-beyond-28-digits",
    ),
    pytest.param(
        listed_item(lastModified=TENTH_OF_A_MICROSECOND_OFF),
        id="version-last-modified-a-tenth-of-a-microsecond-off",
    ),
    pytest.param(
        listed_item(lastModified=BEYOND_28_DIGITS_OFF),
        id="version-last-modified-off-beyond-28-digits",
    ),
    pytest.param(listed_item(writeOrdinal="1"), id="ordinal-as-text"),
    pytest.param(listed_item(writeOrdinal=Decimal("1.5")), id="ordinal-fractional"),
    pytest.param(listed_item(writeOrdinal=Decimal(-1)), id="ordinal-negative"),
    pytest.param(listed_item(writeOrdinal=True), id="ordinal-as-boolean"),
    pytest.param(
        listed_item(lastModified="yesterday"), id="version-last-modified-as-text"
    ),
    pytest.param(
        listed_item(lastModified=Decimal("253402300800")),
        id="version-last-modified-after-year-9999",
    ),
]
CORRUPT_CLAIMED_LAST_MODIFIED = [
    pytest.param("yesterday", id="as-text"),
    pytest.param(True, id="as-boolean"),
    pytest.param(Decimal("253402300800"), id="after-year-9999"),
    pytest.param(Decimal("-62135596801"), id="before-year-1"),
    pytest.param(TENTH_OF_A_MICROSECOND_OFF, id="a-tenth-of-a-microsecond-off"),
    pytest.param(BEYOND_28_DIGITS_OFF, id="off-beyond-28-digits"),
]
CORRUPT_INTENDED_MEMBERS = [
    pytest.param({"writeSequencer": "not-hex"}, id="sequencer-that-is-not-hex"),
    pytest.param({"writeLastModified": "yesterday"}, id="last-modified-as-text"),
    pytest.param(
        {"writeLastModified": Decimal("253402300800")},
        id="last-modified-after-year-9999",
    ),
    pytest.param({"writeOrdinal": Decimal(-1)}, id="ordinal-negative"),
    pytest.param(
        {"object": {**CLAIMED_VERSION, "lastModified": "yesterday"}},
        id="version-last-modified-as-text",
    ),
    pytest.param(
        {"writeLastModified": BEYOND_28_DIGITS_OFF},
        id="last-modified-off-beyond-28-digits",
    ),
    pytest.param(
        {"object": {**CLAIMED_VERSION, "lastModified": BEYOND_28_DIGITS_OFF}},
        id="version-last-modified-off-beyond-28-digits",
    ),
]
CORRUPT_STORED_ORDINALS = [
    pytest.param("1", id="as-text"),
    pytest.param(Decimal("1.5"), id="fractional"),
    pytest.param(Decimal(-1), id="negative"),
    pytest.param(True, id="as-boolean"),
]
UNREADABLE_STATUSES = [
    pytest.param("settled", id="an-unknown-status"),
    pytest.param(7, id="a-status-that-is-a-number"),
]
LIVE_LEASE_STATUSES = [
    pytest.param(ReceiptStatus.PROCESSING, id="processing"),
    pytest.param(ReceiptStatus.PUBLISHING, id="publishing"),
]
UNREAD_ATTRIBUTES_OF_A_BUSY_ITEM = [
    pytest.param({CLAIMED_OBJECT: "claimed"}, id="a-claimed-object-that-is-text"),
    pytest.param({LAST_MODIFIED: "yesterday"}, id="a-last-modified-that-is-text"),
    pytest.param({WRITE_SEQUENCER: "not-hex"}, id="a-sequencer-that-is-not-hex"),
    pytest.param(
        {WRITE_LAST_MODIFIED: "yesterday"}, id="a-write-last-modified-that-is-text"
    ),
    pytest.param({WRITE_ORDINAL: "1"}, id="an-ordinal-that-is-text"),
    pytest.param({"updatedAt": 7}, id="an-update-moment-that-is-a-number"),
    pytest.param({INTENDED_RECEIPT: "staged"}, id="an-intended-receipt-that-is-text"),
]

PrepareObject = Callable[[DynamoReceiptStore], None]


def leave_untouched(_: DynamoReceiptStore) -> None:
    return None


def leave_rewritten_generation(store: DynamoReceiptStore) -> None:
    complete_rewritable(store)
    rewrite(store)


def finalize_after_a_rewrite(store: DynamoReceiptStore) -> None:
    complete_rewritable(store)
    complete_after_rewrite(store)


def rewrite_meanwhile(store: DynamoReceiptStore) -> None:
    rewrite(store)


def rewrite_and_complete_meanwhile(store: DynamoReceiptStore) -> None:
    complete_after_rewrite(store)


REWRITES_LOST_TO_A_RACE = [
    pytest.param(
        rewrite_meanwhile,
        NEWER_EVIDENCE,
        id="the-same-write-already-rewrote-the-generation",
    ),
    pytest.param(
        rewrite_meanwhile,
        NEWEST_EVIDENCE,
        id="a-newer-write-finds-the-rewritten-generation-in-flight",
    ),
    pytest.param(
        rewrite_and_complete_meanwhile,
        NEWER_EVIDENCE,
        id="the-same-write-already-completed-the-generation",
    ),
]


def leave_reopened_quarantine(store: DynamoReceiptStore) -> None:
    complete_rewritable(store, VERSION, ReceiptStatus.QUARANTINED)
    assert store.reopen(VERSION) is True


def hold_rewritten_generation(store: DynamoReceiptStore) -> None:
    complete_rewritable(store)
    claim_after_rewrite(store)


def stage_rewritten_generation(store: DynamoReceiptStore) -> None:
    complete_rewritable(store)
    store.stage(claim_after_rewrite(store), STAGED_ENVELOPES)


def stage_an_intended_receipt_with_evidence(store: DynamoReceiptStore) -> None:
    intended = intended_receipt_with(STORED_SEQUENCER, STORED_LAST_MODIFIED)

    store.stage(acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended)


def claim_a_finalized_generation(store: DynamoReceiptStore) -> None:
    complete_rewritable(store)
    store.claim(VERSION, LEASE)


def complete_with_a_sequencer_alone(store: DynamoReceiptStore) -> None:
    complete_marked(store, (STORED_SEQUENCER, None))


def complete_with_a_last_modified_alone(store: DynamoReceiptStore) -> None:
    complete_marked(store, (None, STORED_LAST_MODIFIED))


def complete_without_evidence(store: DynamoReceiptStore) -> None:
    complete_marked(store, NO_EVIDENCE)


IN_FLIGHT_AFTER_A_FINAL_GENERATION = [
    pytest.param(leave_rewritten_generation, id="rewritten"),
    pytest.param(leave_reopened_quarantine, id="reopened-from-quarantine"),
    pytest.param(hold_rewritten_generation, id="rewritten-and-claimed"),
    pytest.param(stage_rewritten_generation, id="rewritten-and-staged"),
]
WRITES_CARRYING_EVIDENCE = [
    pytest.param(complete_rewritable, id="a-completion"),
    pytest.param(leave_rewritten_generation, id="a-rewrite"),
    pytest.param(finalize_after_a_rewrite, id="a-completion-after-a-rewrite"),
    pytest.param(leave_reopened_quarantine, id="a-quarantine-reopen"),
    pytest.param(stage_an_intended_receipt_with_evidence, id="a-staging"),
    pytest.param(claim_a_finalized_generation, id="a-refused-claim"),
]


REFUSED_REWRITES = [
    pytest.param(complete_rewritable, STORED_EVIDENCE, id="not-newer"),
    pytest.param(complete_without_evidence, NEWER_EVIDENCE, id="no-stored-evidence"),
    pytest.param(hold_lease, NEWER_EVIDENCE, id="in-flight"),
    pytest.param(leave_untouched, NEWER_EVIDENCE, id="unknown"),
    pytest.param(
        finalize_after_a_rewrite, NEWER_EVIDENCE, id="identical-to-the-last-rewrite"
    ),
]
COMPARED_BY_A_REWRITE = [
    pytest.param(
        complete_rewritable,
        NEWER_EVIDENCE,
        STORED_PAIR,
        None,
        id="a-first-rewrite",
    ),
    pytest.param(
        finalize_after_a_rewrite,
        NEWEST_EVIDENCE,
        NEWER_PAIR,
        1,
        id="a-second-rewrite",
    ),
    pytest.param(
        complete_with_a_sequencer_alone,
        NEWER_EVIDENCE,
        (STORED_SEQUENCER, None),
        None,
        id="a-sequencer-alone",
    ),
    pytest.param(
        complete_with_a_last_modified_alone,
        NEWER_EVIDENCE,
        (None, STORED_LAST_MODIFIED),
        None,
        id="a-last-modified-alone",
    ),
]
CORRUPT_MARKS = [
    case
    for case in CORRUPT_WRITE_EVIDENCE
    if not any(word in str(case.id) for word in ("ordinal", "version"))
]
CLAIM_OUTCOMES = [
    pytest.param(leave_untouched, ClaimStatus.ACQUIRED, id="acquired"),
    pytest.param(hold_lease, ClaimStatus.BUSY, id="busy"),
    pytest.param(finalize_object, ClaimStatus.FINALIZED, id="finalized"),
    pytest.param(
        leave_rewritten_generation, ClaimStatus.ACQUIRED, id="acquired-after-a-rewrite"
    ),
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


def stored_item(table: Table, version: ObjectVersion = VERSION) -> StoredItem:
    return table.get_item(Key=item_key(version), ConsistentRead=True)["Item"]


def write_attributes_of(item: RawItem) -> dict[str, object]:
    stored_as_null = [
        name for name in WRITE_ATTRIBUTES if name in item and item[name] is None
    ]
    assert stored_as_null == []

    return {name: item.get(name) for name in WRITE_ATTRIBUTES}


def expected_write_attributes(
    sequencer_text: str | None = None,
    seconds: Decimal | None = None,
    ordinal: int | None = None,
) -> dict[str, object]:
    return {
        WRITE_SEQUENCER: sequencer_text,
        WRITE_LAST_MODIFIED: seconds,
        WRITE_ORDINAL: ordinal,
    }


def expected_mark(pair: EvidencePair, ordinal: int | None = None) -> dict[str, object]:
    sequencer, last_modified = pair

    return expected_write_attributes(
        None if sequencer is None else sequencer.value,
        None if last_modified is None else epoch_seconds_of(last_modified),
        ordinal,
    )


def without_ordinal(mark: Mapping[str, object]) -> dict[str, object]:
    return {name: value for name, value in mark.items() if name != WRITE_ORDINAL}


def evidence_without_either_field() -> WriteEvidence:
    evidence = object.__new__(WriteEvidence)
    object.__setattr__(evidence, "sequencer", None)
    object.__setattr__(evidence, "last_modified", None)

    return evidence


def entry_of(item: Mapping[str, object], name: str) -> Mapping[str, object]:
    entry = item[name]
    assert isinstance(entry, Mapping)

    return entry


def complete_with(store: DynamoReceiptStore, receipt: Receipt) -> None:
    store.complete(acquired_claim(store, receipt.version), receipt)


def complete_marked(
    store: DynamoReceiptStore,
    pair: EvidencePair,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
) -> None:
    complete_with(store, receipt_with_evidence(*pair, status=status))


def listed_receipts_of(
    store: DynamoReceiptStore, status: ReceiptStatus = ReceiptStatus.COMMITTED
) -> list[Receipt]:
    return list(store.receipts_for_table(INVENTORY, status))


def last_modified_of(receipt: Receipt) -> datetime:
    assert receipt.last_modified is not None

    return receipt.last_modified


def version_last_modified_of(version: ObjectVersion) -> datetime:
    assert version.last_modified is not None

    return version.last_modified


def version_at(moment: datetime, version: ObjectVersion = VERSION) -> ObjectVersion:
    return replace(version, last_modified=moment)


def detailed_receipt(status: ReceiptStatus) -> Receipt:
    return receipt_with_every_detail(
        status, sequencer=STORED_SEQUENCER, last_modified=STORED_LAST_MODIFIED
    )


def evidence_members_of(evidence: WriteEvidence) -> dict[str, object]:
    members: dict[str, object] = {}
    if evidence.sequencer is not None:
        members["sequencer"] = evidence.sequencer.value
    if evidence.last_modified is not None:
        members[LAST_MODIFIED] = epoch_seconds_of(evidence.last_modified)

    return members


def claimed_object_after(
    version: ObjectVersion, evidence: WriteEvidence
) -> dict[str, object]:
    kept = {
        name: value
        for name, value in claimed_object_of(version).items()
        if name != "sequencer"
    }

    return {**kept, **evidence_members_of(evidence)}


def intended_receipt_with(
    sequencer: Sequencer | None,
    last_modified: datetime | None,
    version: ObjectVersion = DESCRIBED_VERSION,
) -> Receipt:
    return Receipt(
        version,
        ReceiptStatus.COMMITTED,
        PARTITION,
        FINGERPRINT,
        EXACT_COUNT,
        INVENTORY,
        sequencer=sequencer,
        last_modified=last_modified,
    )


def update_parameters_of(
    recorded_requests: list[RecordedRequest],
) -> Mapping[str, object]:
    assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM]

    return recorded_requests[1].parameters


def text_parameter(parameters: Mapping[str, object], name: str) -> str:
    value = parameters[name]
    assert isinstance(value, str)

    return value


def mapping_parameter(
    parameters: Mapping[str, object], name: str
) -> Mapping[str, object]:
    value = parameters.get(name, {})
    assert isinstance(value, Mapping)

    return value


def resolved_expression(parameters: Mapping[str, object], name: str) -> str:
    names = mapping_parameter(parameters, "ExpressionAttributeNames")
    expression = text_parameter(parameters, name)

    return NAME_PLACEHOLDER.sub(lambda match: str(names[match.group()]), expression)


def compared_value_of(parameters: Mapping[str, object], attribute: str) -> object:
    condition = resolved_expression(parameters, "ConditionExpression")
    values = mapping_parameter(parameters, "ExpressionAttributeValues")
    compared = re.findall(rf"\b{attribute} = (:\w+)", condition)
    absent = re.findall(rf"attribute_not_exists\({attribute}\)", condition)

    assert len(compared) + len(absent) == 1
    return values[compared[0]] if compared else None


def mark_compared_by(parameters: Mapping[str, object]) -> dict[str, object]:
    return {
        name: compared_value_of(parameters, name)
        for name in (WRITE_SEQUENCER, WRITE_LAST_MODIFIED)
    }


def state_compared_by(parameters: Mapping[str, object]) -> dict[str, object]:
    return {
        "status": compared_value_of(parameters, "status"),
        **mark_compared_by(parameters),
        WRITE_ORDINAL: compared_value_of(parameters, WRITE_ORDINAL),
    }


def update_clauses_of(parameters: Mapping[str, object]) -> dict[str, list[str]]:
    parts = UPDATE_CLAUSE_KEYWORD.split(
        resolved_expression(parameters, "UpdateExpression")
    )

    return {
        keyword: [item.strip() for item in body.split(",")]
        for keyword, body in zip(parts[1::2], parts[2::2], strict=True)
    }


def update_assignments_of(
    parameters: Mapping[str, object], keyword: str
) -> dict[str, object]:
    values = mapping_parameter(parameters, "ExpressionAttributeValues")
    separator = " = " if keyword == "SET" else " "
    assignments: dict[str, object] = {}
    for item in update_clauses_of(parameters).get(keyword, []):
        path, placeholder = item.split(separator)
        assignments[path] = values[placeholder]

    return assignments


def update_removals_of(parameters: Mapping[str, object]) -> list[str]:
    return update_clauses_of(parameters).get("REMOVE", [])


def assert_records_the_mark(
    parameters: Mapping[str, object], pair: EvidencePair
) -> None:
    mark = without_ordinal(expected_mark(pair))
    assigned = update_assignments_of(parameters, "SET")
    removed = set(update_removals_of(parameters))

    assert {name: assigned[name] for name in mark if name in assigned} == {
        name: value for name, value in mark.items() if value is not None
    }
    assert {name for name in mark if name in removed} == {
        name for name, value in mark.items() if value is None
    }


def projected_attributes_of(parameters: Mapping[str, object]) -> set[str] | None:
    if "ProjectionExpression" not in parameters:
        return None
    projection = resolved_expression(parameters, "ProjectionExpression")

    return set(re.split(r"\s*,\s*", projection.strip()))


def assert_consistent_read_of(
    read: RecordedRequest, version: ObjectVersion, attributes: set[str]
) -> None:
    projected = projected_attributes_of(read.parameters)

    assert read.operation == GET_ITEM
    assert read.parameters["Key"] == item_key(version)
    assert read.parameters["ConsistentRead"] is True
    assert projected is None or attributes <= projected


def claim_over_a_mark(
    store: DynamoReceiptStore,
    recorded_requests: list[RecordedRequest],
    pair: EvidencePair,
) -> Claim:
    complete_marked(store, pair, ReceiptStatus.QUARANTINED)
    assert store.reopen(VERSION) is True
    claim = acquired_claim(store)
    recorded_requests.clear()

    return claim


def marked_as(
    item: RawItem, pair: EvidencePair, ordinal: int | None = None
) -> dict[str, object]:
    unmarked = {
        name: value for name, value in item.items() if name not in WRITE_ATTRIBUTES
    }
    marks = {
        name: value
        for name, value in expected_mark(pair, ordinal).items()
        if value is not None
    }

    return {**unmarked, **marks}


def read_next(stubber: Stubber, item: RawItem) -> None:
    stubber.add_response("get_item", {"Item": wire(item)})


def lose_races(stubber: Stubber, stored: RawItem, rounds: int) -> None:
    for _ in range(rounds):
        read_next(stubber, stored)
        stubber.add_client_error("update_item", CONDITION_FAILED)


def race_once_before(
    table: Table, operation: str, intruder: Callable[[], None]
) -> None:
    events = table.meta.client.meta.events
    event = f"provide-client-params.dynamodb.{operation}"

    def intrude(**_: object) -> None:
        events.unregister(event, intrude)
        intruder()

    events.register(event, intrude)


def merge_as(
    monkeypatch: pytest.MonkeyPatch, merged: WriteEvidence
) -> list[tuple[WriteEvidence, WriteEvidence]]:
    merges: list[tuple[WriteEvidence, WriteEvidence]] = []

    def merge(held: WriteEvidence, seen: WriteEvidence) -> WriteEvidence:
        merges.append((held, seen))

        return merged

    monkeypatch.setattr(WriteEvidence, "merged_with", merge)

    return merges


def decide_rewrites_as(
    monkeypatch: pytest.MonkeyPatch, decision: bool
) -> list[tuple[Receipt, WriteEvidence]]:
    decided: list[tuple[Receipt, WriteEvidence]] = []

    def decide(stored: Receipt, evidence: WriteEvidence) -> bool:
        decided.append((stored, evidence))

        return decision

    monkeypatch.setattr(Receipt, "is_rewritten_by", decide)

    return decided


def assert_declares_exactly_what_it_uses(parameters: Mapping[str, object]) -> None:
    expressions = (
        f"{text_parameter(parameters, 'UpdateExpression')} "
        f"{text_parameter(parameters, 'ConditionExpression')}"
    )
    names = mapping_parameter(parameters, "ExpressionAttributeNames")
    values = mapping_parameter(parameters, "ExpressionAttributeValues")

    assert set(names) == set(NAME_PLACEHOLDER.findall(expressions))
    assert set(values) == set(VALUE_PLACEHOLDER.findall(expressions))


def assert_reported_with_keys_and_cause(
    raised: pytest.ExceptionInfo[StateError], item: RawItem
) -> None:
    assert str(raised.value).startswith(f"{location_of(item)}: ")
    assert raised.value.__cause__ is not None


class TestDynamoWriteEvidenceItems:
    @pytest.mark.parametrize(
        ("sequencer", "last_modified", "text", "seconds"), COMPLETED_EVIDENCE
    )
    def test_a_completion_stores_the_write_evidence_apart_from_the_version_sequencer(
        self,
        table: Table,
        store: DynamoReceiptStore,
        sequencer: Sequencer | None,
        last_modified: datetime | None,
        text: str | None,
        seconds: Decimal | None,
    ) -> None:
        receipt = receipt_with_evidence(sequencer, last_modified, SEQUENCED_VERSION)

        complete_with(store, receipt)

        item = raw_item(table, SEQUENCED_VERSION)
        assert write_attributes_of(item) == expected_write_attributes(text, seconds)
        assert item["sequencer"] == SEQUENCED_VERSION.sequencer

    @pytest.mark.parametrize(("spelling", "stored"), SEQUENCER_SPELLINGS)
    def test_the_write_sequencer_is_stored_padded_and_in_upper_case(
        self, table: Table, store: DynamoReceiptStore, spelling: str, stored: str
    ) -> None:
        complete_with(store, receipt_with_evidence(Sequencer(spelling)))

        item = raw_item(table)
        listed = listed_receipts_of(store)

        assert item[WRITE_SEQUENCER] == stored
        assert [receipt.sequencer for receipt in listed] == [Sequencer(spelling)]

    @pytest.mark.parametrize(("first", "caller", "merged"), MERGED_EVIDENCE)
    def test_a_completion_after_a_quarantine_reopen_stores_the_evidence_of_the_newest_write_seen_and_no_blend(
        self,
        table: Table,
        store: DynamoReceiptStore,
        first: EvidencePair,
        caller: EvidencePair,
        merged: EvidencePair,
    ) -> None:
        complete_marked(store, first, ReceiptStatus.QUARANTINED)
        store.reopen(VERSION)

        store.complete(
            acquired_claim(store),
            receipt_with_evidence(*caller, status=ReceiptStatus.IGNORED),
        )

        assert write_attributes_of(raw_item(table)) == expected_mark(merged)

    @pytest.mark.parametrize("pair", [STORED_PAIR, (STORED_SEQUENCER, None)])
    def test_a_quarantine_reopen_keeps_the_write_evidence_of_the_generation(
        self, table: Table, store: DynamoReceiptStore, pair: EvidencePair
    ) -> None:
        complete_marked(store, pair, ReceiptStatus.QUARANTINED)

        reopened = store.reopen(VERSION)

        assert reopened is True
        assert write_attributes_of(raw_item(table)) == expected_mark(pair)

    @pytest.mark.parametrize("given", GIVEN_WRITE_ORDINALS)
    def test_a_write_ordinal_given_with_a_first_completion_is_never_stored(
        self, table: Table, store: DynamoReceiptStore, given: int
    ) -> None:
        complete_with(store, replace(rewritable_receipt(), write_ordinal=given))

        item = raw_item(table)

        assert WRITE_ORDINAL not in item

    @pytest.mark.parametrize("given", GIVEN_WRITE_ORDINALS)
    def test_a_completion_after_a_rewrite_keeps_the_stored_write_ordinal(
        self, table: Table, store: DynamoReceiptStore, given: int
    ) -> None:
        complete_rewritable(store)
        rewrite(store)
        completed = replace(receipt_after_rewrite(), write_ordinal=given)

        store.complete(acquired_claim(store), completed)

        assert write_attributes_of(raw_item(table)) == expected_write_attributes(
            NEWER_SEQUENCER_TEXT, NEWER_SECONDS, 1
        )

    def test_an_item_stored_before_write_evidence_is_listed_without_any(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        table.put_item(Item=listed_item())

        listed = listed_receipts_of(store)

        assert [
            (receipt.sequencer, receipt.last_modified, receipt.write_ordinal)
            for receipt in listed
        ] == [(None, None, 0)]


class TestDynamoLastModifiedRoundTrip:
    @pytest.mark.parametrize("moment", MOMENTS)
    def test_a_receipt_last_modified_is_stored_as_epoch_seconds_and_read_back_exactly(
        self, table: Table, store: DynamoReceiptStore, moment: datetime
    ) -> None:
        complete_with(store, receipt_with_evidence(last_modified=moment))

        item = raw_item(table)
        listed = listed_receipts_of(store)

        assert item[WRITE_LAST_MODIFIED] == epoch_seconds_of(moment)
        assert [last_modified_of(receipt) for receipt in listed] == [moment]
        assert last_modified_of(listed[0]).tzinfo == UTC

    @pytest.mark.parametrize("moment", MOMENTS)
    def test_the_last_modified_of_a_claimed_version_is_stored_twice_and_read_back_exactly(
        self, table: Table, store: DynamoReceiptStore, moment: datetime
    ) -> None:
        store.claim(version_at(moment), LEASE)

        item = raw_item(table)
        in_flight = store.receipts_for_object(KEY).in_flight

        assert item[LAST_MODIFIED] == epoch_seconds_of(moment)
        assert entry_of(item, CLAIMED_OBJECT)[LAST_MODIFIED] == epoch_seconds_of(moment)
        assert [version_last_modified_of(version) for version in in_flight] == [moment]
        assert version_last_modified_of(in_flight[0]).tzinfo == UTC

    @pytest.mark.parametrize("moment", MOMENTS)
    def test_the_last_modified_of_a_completed_version_is_stored_and_read_back_exactly(
        self, table: Table, store: DynamoReceiptStore, moment: datetime
    ) -> None:
        version = version_at(moment)

        complete_with(store, Receipt(version, ReceiptStatus.COMMITTED, table=INVENTORY))

        item = raw_item(table)
        listed = listed_receipts_of(store)
        assert item[LAST_MODIFIED] == epoch_seconds_of(moment)
        assert [version_last_modified_of(r.version) for r in listed] == [moment]
        assert version_last_modified_of(listed[0].version).tzinfo == UTC

    @pytest.mark.parametrize("moment", BOUNDARY_MOMENTS)
    @pytest.mark.parametrize(("step", "rewrites"), MOMENT_STEPS)
    def test_evidence_one_microsecond_later_rewrites_at_the_ends_of_the_calendar(
        self,
        store: DynamoReceiptStore,
        moment: datetime,
        step: timedelta,
        rewrites: bool,
    ) -> None:
        complete_with(store, receipt_with_evidence(last_modified=moment))

        rewritten = store.reopen_rewritten(
            VERSION, WriteEvidence(last_modified=moment + step)
        )

        assert rewritten is rewrites


class TestDynamoVersionLastModifiedItems:
    def test_a_claim_of_a_version_without_a_last_modified_stores_none(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        store.claim(VERSION, LEASE)

        item = raw_item(table)

        assert LAST_MODIFIED not in item
        assert LAST_MODIFIED not in entry_of(item, CLAIMED_OBJECT)

    @pytest.mark.parametrize(
        ("held", "taker", "seconds"), STEPS_OF_VERSION_LAST_MODIFIED
    )
    def test_a_takeover_replaces_the_last_modified_of_the_expired_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        clock: ManualClock,
        held: ObjectVersion,
        taker: ObjectVersion,
        seconds: Decimal | None,
    ) -> None:
        store.claim(held, LEASE)
        let_lease_expire(clock)

        store.claim(taker, LEASE)

        item = raw_item(table)
        assert item.get(LAST_MODIFIED) == seconds
        assert entry_of(item, CLAIMED_OBJECT).get(LAST_MODIFIED) == seconds

    @pytest.mark.parametrize(
        ("claimed", "completed", "seconds"), STEPS_OF_VERSION_LAST_MODIFIED
    )
    def test_a_completion_replaces_the_last_modified_of_the_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        claimed: ObjectVersion,
        completed: ObjectVersion,
        seconds: Decimal | None,
    ) -> None:
        holder = acquired_claim(store, claimed)

        store.complete(
            holder, Receipt(completed, ReceiptStatus.COMMITTED, table=INVENTORY)
        )

        assert raw_item(table).get(LAST_MODIFIED) == seconds


class TestDynamoCompleteRequests:
    def test_a_completion_reads_the_write_evidence_consistently_before_its_one_conditional_update(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        claim = acquired_claim(store)
        recorded_requests.clear()

        store.complete(claim, rewritable_receipt())

        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM]
        assert_consistent_read_of(
            recorded_requests[0], VERSION, {WRITE_SEQUENCER, WRITE_LAST_MODIFIED}
        )
        assert recorded_requests[1].parameters["Key"] == item_key(VERSION)

    @pytest.mark.parametrize("pair", STORED_MARKS)
    def test_the_condition_of_a_completion_fences_the_token_and_compares_the_write_evidence_it_read(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        pair: EvidencePair,
    ) -> None:
        claim = claim_over_a_mark(store, recorded_requests, pair)

        store.complete(claim, receipt_with_evidence(status=ReceiptStatus.IGNORED))

        parameters = update_parameters_of(recorded_requests)
        assert compared_value_of(parameters, "token") == token_of(claim)
        assert mark_compared_by(parameters) == without_ordinal(expected_mark(pair))

    @pytest.mark.parametrize(
        ("held", "caller", "recorded"), COMPLETIONS_RECORDING_A_MARK
    )
    def test_a_completion_sets_each_write_evidence_field_the_mark_has_and_removes_each_it_lacks(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        held: EvidencePair,
        caller: EvidencePair,
        recorded: EvidencePair,
    ) -> None:
        claim = claim_over_a_mark(store, recorded_requests, held)

        store.complete(
            claim, receipt_with_evidence(*caller, status=ReceiptStatus.IGNORED)
        )

        assert_records_the_mark(update_parameters_of(recorded_requests), recorded)


class TestDynamoReopenRewrittenRequests:
    @pytest.mark.parametrize(
        "version",
        [VERSIONED_VERSION, VERSIONED_CHECKSUMMED_VERSION, SEQUENCED_VERSIONED_VERSION],
        ids=["version-id", "version-id-with-a-checksum", "version-id-with-a-sequencer"],
    )
    def test_a_version_id_generation_is_refused_without_a_request(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        version: ObjectVersion,
    ) -> None:
        complete_rewritable(store, version)
        recorded_requests.clear()

        rewritten = store.reopen_rewritten(version, NEWER_EVIDENCE)

        assert rewritten is False
        assert recorded_requests == []

    def test_an_unknown_version_id_generation_is_refused_without_a_request(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        rewritten = store.reopen_rewritten(VERSIONED_VERSION, NEWER_EVIDENCE)

        assert rewritten is False
        assert recorded_requests == []

    def test_evidence_with_neither_field_is_refused_without_a_request(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        complete_rewritable(store)
        recorded_requests.clear()

        rewritten = store.reopen_rewritten(VERSION, evidence_without_either_field())

        assert rewritten is False
        assert recorded_requests == []

    def test_a_rewrite_is_one_consistent_read_then_one_conditional_update(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        complete_rewritable(store)
        recorded_requests.clear()

        rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten is True
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM]
        assert_consistent_read_of(
            recorded_requests[0],
            VERSION,
            {
                "status",
                WRITE_SEQUENCER,
                WRITE_LAST_MODIFIED,
                WRITE_ORDINAL,
                CLAIMED_OBJECT,
            },
        )
        assert recorded_requests[1].parameters["Key"] == item_key(VERSION)

    @pytest.mark.parametrize(("prepare", "evidence"), REFUSED_REWRITES)
    def test_a_refused_rewrite_is_one_consistent_read_and_no_update(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        prepare: PrepareObject,
        evidence: WriteEvidence,
    ) -> None:
        prepare(store)
        recorded_requests.clear()

        rewritten = store.reopen_rewritten(VERSION, evidence)

        assert rewritten is False
        assert operations_of(recorded_requests) == [GET_ITEM]
        assert recorded_requests[0].parameters["ConsistentRead"] is True

    @pytest.mark.parametrize(("prepare", "evidence"), REFUSED_REWRITES)
    def test_a_refused_rewrite_leaves_the_table_as_it_was(
        self,
        table: Table,
        store: DynamoReceiptStore,
        prepare: PrepareObject,
        evidence: WriteEvidence,
    ) -> None:
        prepare(store)
        before = list(stored_items(table))

        store.reopen_rewritten(VERSION, evidence)

        assert list(stored_items(table)) == before

    @pytest.mark.parametrize(
        ("prepare", "evidence", "pair", "ordinal"), COMPARED_BY_A_REWRITE
    )
    def test_the_condition_of_a_rewrite_compares_the_status_and_the_write_evidence_it_read(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        prepare: PrepareObject,
        evidence: WriteEvidence,
        pair: EvidencePair,
        ordinal: int | None,
    ) -> None:
        prepare(store)
        recorded_requests.clear()

        store.reopen_rewritten(VERSION, evidence)

        assert state_compared_by(update_parameters_of(recorded_requests)) == {
            "status": ReceiptStatus.COMMITTED.value,
            **expected_mark(pair, ordinal),
        }

    def test_the_update_of_a_rewrite_records_the_evidence_and_leaves_no_index_entry(
        self, store: DynamoReceiptStore, recorded_requests: list[RecordedRequest]
    ) -> None:
        complete_rewritable(store)
        recorded_requests.clear()

        store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        parameters = update_parameters_of(recorded_requests)
        assigned = update_assignments_of(parameters, "SET")
        assert assigned["status"] == ReceiptStatus.PROCESSING.value
        assert assigned[WRITE_SEQUENCER] == NEWER_SEQUENCER_TEXT
        assert assigned[WRITE_LAST_MODIFIED] == NEWER_SECONDS
        assert assigned[f"{CLAIMED_OBJECT}.sequencer"] == NEWER_SEQUENCER_TEXT
        assert assigned[f"{CLAIMED_OBJECT}.{LAST_MODIFIED}"] == NEWER_SECONDS
        assert update_assignments_of(parameters, "ADD") == {WRITE_ORDINAL: 1}
        assert {"gsi1pk", "gsi1sk"} <= set(update_removals_of(parameters))
        assert "gsi1pk" not in assigned

    @pytest.mark.parametrize(("evidence", "recorded"), REWRITES_BY_A_NEWER_WRITE)
    def test_the_update_of_a_rewrite_sets_each_write_evidence_field_the_newer_write_has_and_removes_each_it_lacks(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        evidence: WriteEvidence,
        recorded: EvidencePair,
    ) -> None:
        complete_rewritable(store)
        recorded_requests.clear()

        store.reopen_rewritten(VERSION, evidence)

        assert_records_the_mark(update_parameters_of(recorded_requests), recorded)

    @pytest.mark.parametrize(
        ("held", "evidence", "recorded"), REWRITES_OF_A_MARKED_GENERATION
    )
    def test_a_rewrite_of_a_marked_generation_records_the_mark_it_leaves_and_removes_the_rest(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        held: EvidencePair,
        evidence: WriteEvidence,
        recorded: EvidencePair,
    ) -> None:
        complete_marked(store, held)
        recorded_requests.clear()

        rewritten = store.reopen_rewritten(VERSION, evidence)

        assert rewritten is True
        assert_records_the_mark(update_parameters_of(recorded_requests), recorded)
        item = raw_item(table)
        assert write_attributes_of(item) == expected_mark(recorded, 1)
        assert dict(entry_of(item, CLAIMED_OBJECT)) == claimed_object_after(
            VERSION, evidence
        )

    @pytest.mark.parametrize("evidence", NEWER_EVIDENCE_SHAPES)
    def test_the_update_of_a_rewrite_is_in_string_form_declaring_exactly_what_it_uses(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        evidence: WriteEvidence,
    ) -> None:
        complete_rewritable(store)
        recorded_requests.clear()

        store.reopen_rewritten(VERSION, evidence)

        assert_declares_exactly_what_it_uses(update_parameters_of(recorded_requests))

    @pytest.mark.parametrize("prepare", WRITES_CARRYING_EVIDENCE)
    def test_the_last_write_of_a_generation_with_evidence_declares_exactly_what_it_uses(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        prepare: PrepareObject,
    ) -> None:
        prepare(store)

        last = recorded_requests[-1]

        assert last.operation == UPDATE_ITEM
        assert_declares_exactly_what_it_uses(last.parameters)

    @pytest.mark.parametrize("failing", ["get_item", "update_item"])
    def test_a_throttled_rewrite_is_not_swallowed(
        self,
        table: Table,
        store: DynamoReceiptStore,
        failing: str,
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        with Stubber(table.meta.client) as stubber:
            if failing == "update_item":
                read_next(stubber, stored)
            stubber.add_client_error(failing, THROTTLING)

            with pytest.raises(ClientError) as raised:
                store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert raised.value.response["Error"]["Code"] == THROTTLING


class TestDynamoRewriteDecision:
    def test_the_decision_to_rewrite_is_the_one_the_domain_makes_on_the_stored_evidence(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        complete_rewritable(store)
        recorded_requests.clear()
        decided = decide_rewrites_as(monkeypatch, True)

        rewritten = store.reopen_rewritten(VERSION, STORED_EVIDENCE)

        assert rewritten is True
        assert [
            ((stored.sequencer, stored.last_modified), evidence)
            for stored, evidence in decided
        ] == [(STORED_PAIR, STORED_EVIDENCE)]
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM]
        assert raw_item(table)[WRITE_ORDINAL] == 1

    def test_a_refusal_by_the_domain_issues_no_update(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        complete_rewritable(store)
        before = list(stored_items(table))
        recorded_requests.clear()
        decide_rewrites_as(monkeypatch, False)

        rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten is False
        assert operations_of(recorded_requests) == [GET_ITEM]
        assert list(stored_items(table)) == before


class TestDynamoWriteEvidenceMerge:
    def test_a_completion_records_the_mark_the_domain_merges_from_the_stored_and_the_given_evidence(
        self,
        table: Table,
        store: DynamoReceiptStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        complete_marked(store, STORED_PAIR, ReceiptStatus.QUARANTINED)
        store.reopen(VERSION)
        holder = acquired_claim(store)
        merges = merge_as(monkeypatch, WriteEvidence(NEWEST_SEQUENCER))

        store.complete(
            holder, receipt_with_evidence(*NEWER_PAIR, status=ReceiptStatus.IGNORED)
        )

        assert merges == [(WriteEvidence(*STORED_PAIR), WriteEvidence(*NEWER_PAIR))]
        assert write_attributes_of(raw_item(table)) == expected_mark(
            (NEWEST_SEQUENCER, None)
        )

    def test_a_rewrite_records_the_mark_the_domain_merges_from_the_stored_mark_and_the_evidence(
        self,
        table: Table,
        store: DynamoReceiptStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        complete_rewritable(store)
        merges = merge_as(
            monkeypatch, WriteEvidence(last_modified=NEWEST_LAST_MODIFIED)
        )

        rewrite(store, VERSION, NEWER_EVIDENCE)

        assert merges == [(WriteEvidence(*STORED_PAIR), NEWER_EVIDENCE)]
        assert write_attributes_of(raw_item(table)) == expected_mark(
            (None, NEWEST_LAST_MODIFIED), 1
        )


class TestDynamoRewriteAgainstConcurrentWrites:
    def test_every_round_of_a_rewrite_is_decided_by_the_domain_on_what_it_read(
        self,
        table: Table,
        store: DynamoReceiptStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        decided = decide_rewrites_as(monkeypatch, True)
        with Stubber(table.meta.client) as stubber:
            lose_races(stubber, stored, 1)
            read_next(stubber, marked_as(stored, OLDER_PAIR, 1))
            stubber.add_response("update_item", {})

            rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert rewritten is True
        assert [
            (receipt.sequencer, receipt.last_modified) for receipt, _ in decided
        ] == [STORED_PAIR, OLDER_PAIR]

    def test_a_rewrite_that_lost_two_races_still_gets_its_third_round(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            lose_races(stubber, stored, REWRITE_ATTEMPTS - 1)
            read_next(stubber, stored)
            stubber.add_response("update_item", {})

            rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert rewritten is True
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM] * (
            REWRITE_ATTEMPTS
        )

    def test_a_rewrite_that_lost_two_races_and_finds_the_item_settled_on_its_third_read_is_refused_not_failed(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            lose_races(stubber, stored, REWRITE_ATTEMPTS - 1)
            read_next(stubber, marked_as(stored, NEWER_PAIR, 1))

            rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert rewritten is False
        assert operations_of(recorded_requests) == [
            *([GET_ITEM, UPDATE_ITEM] * (REWRITE_ATTEMPTS - 1)),
            GET_ITEM,
        ]

    def test_a_rewrite_that_lost_a_race_to_the_expiry_of_the_item_is_refused(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            lose_races(stubber, stored, 1)
            stubber.add_response("get_item", {})

            rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert rewritten is False
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM, GET_ITEM]

    @pytest.mark.parametrize(("meanwhile", "evidence"), REWRITES_LOST_TO_A_RACE)
    def test_a_rewrite_that_lost_a_race_to_a_rewrite_of_the_same_or_older_evidence_is_refused_and_leaves_what_the_winner_wrote(
        self,
        table: Table,
        store: DynamoReceiptStore,
        meanwhile: PrepareObject,
        evidence: WriteEvidence,
    ) -> None:
        complete_rewritable(store)
        winners: list[list[RawItem]] = []

        def win_the_race() -> None:
            meanwhile(store)
            winners.append(list(stored_items(table)))

        race_once_before(table, UPDATE_ITEM, win_the_race)

        rewritten = store.reopen_rewritten(VERSION, evidence)

        assert rewritten is False
        assert list(stored_items(table)) == winners[0]
        assert write_attributes_of(raw_item(table)) == expected_mark(NEWER_PAIR, 1)

    def test_a_rewrite_that_lost_a_race_to_a_completion_of_an_older_write_still_rewrites_with_the_newer_evidence(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_rewritable(store)
        race_once_before(
            table, UPDATE_ITEM, lambda: rewrite_and_complete_meanwhile(store)
        )

        rewritten = store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        item = raw_item(table)
        assert rewritten is True
        assert write_attributes_of(item) == expected_mark(NEWEST_PAIR, 2)
        assert dict(entry_of(item, CLAIMED_OBJECT)) == claimed_object_after(
            VERSION, NEWEST_EVIDENCE
        )

    def test_a_rewrite_that_lost_a_race_is_decided_again_on_a_fresh_read(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            read_next(stubber, stored)
            stubber.add_client_error("update_item", CONDITION_FAILED)
            read_next(stubber, marked_as(stored, NEWER_PAIR, 1))

            rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert rewritten is False
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM, GET_ITEM]

    def test_a_rewrite_that_lost_a_race_but_is_still_newer_compares_what_it_read_again(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            read_next(stubber, stored)
            stubber.add_client_error("update_item", CONDITION_FAILED)
            read_next(stubber, marked_as(stored, OLDER_PAIR, 1))
            stubber.add_response("update_item", {})

            rewritten = store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        first, second = (
            request.parameters
            for request in recorded_requests
            if request.operation == UPDATE_ITEM
        )
        assert rewritten is True
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM] * 2
        assert state_compared_by(first) == {
            "status": ReceiptStatus.COMMITTED.value,
            **expected_mark(STORED_PAIR),
        }
        assert state_compared_by(second) == {
            "status": ReceiptStatus.COMMITTED.value,
            **expected_mark(OLDER_PAIR, 1),
        }

    def test_a_rewrite_that_keeps_losing_races_gives_up_after_three_attempts_as_transient(
        self,
        table: Table,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
    ) -> None:
        complete_rewritable(store)
        stored = raw_item(table)
        recorded_requests.clear()
        with Stubber(table.meta.client) as stubber:
            for _ in range(REWRITE_ATTEMPTS):
                read_next(stubber, stored)
                stubber.add_client_error("update_item", CONDITION_FAILED)

            with pytest.raises(TransientError):
                store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

            stubber.assert_no_pending_responses()
        assert operations_of(recorded_requests) == [GET_ITEM, UPDATE_ITEM] * (
            REWRITE_ATTEMPTS
        )

    def test_a_final_item_without_a_claimed_object_is_reported_with_the_keys(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        item = {
            **listed_item(0),
            WRITE_SEQUENCER: STORED_SEQUENCER_TEXT,
            WRITE_LAST_MODIFIED: STORED_SECONDS,
        }
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.reopen_rewritten(version_numbered(0), NEWER_EVIDENCE)

        assert str(raised.value).startswith(location_of(item))


class TestDynamoReopenRewrittenItems:
    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_rewrite_returns_the_generation_to_processing_without_an_index_entry(
        self, table: Table, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        store.complete(acquired_claim(store), detailed_receipt(status))
        assert set(REMOVED_FROM_A_FINAL_ITEM) <= set(raw_item(table))

        rewrite(store)

        item = raw_item(table)
        assert item["status"] == "processing"
        assert item[WRITE_ORDINAL] == 1
        assert not set(REMOVED_FROM_A_FINAL_ITEM) & set(item)
        assert listed_receipts_of(store, status) == []

    def test_a_rewrite_clears_what_a_stale_holder_left_on_the_item(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_rewritable(store)
        table.put_item(
            Item={
                **stored_item(table),
                "token": OTHER_HOLDER_TOKEN,
                "leaseUntil": milliseconds_since_epoch(START + LEASE),
                "pendingEnvelopes": b"[]",
                INTENDED_RECEIPT: {"status": "committed", "object": CLAIMED_VERSION},
            }
        )

        rewrite(store)

        item = raw_item(table)
        assert {"token", "leaseUntil", "pendingEnvelopes", INTENDED_RECEIPT}.isdisjoint(
            item
        )

    @pytest.mark.parametrize("version", REWRITABLE_VERSIONS)
    @pytest.mark.parametrize("evidence", NEWER_EVIDENCE_SHAPES)
    def test_a_rewrite_replaces_the_claimed_object_members_the_evidence_covers(
        self,
        table: Table,
        store: DynamoReceiptStore,
        version: ObjectVersion,
        evidence: WriteEvidence,
    ) -> None:
        complete_rewritable(store, version)

        rewrite(store, version, evidence)

        claimed = entry_of(raw_item(table, version), CLAIMED_OBJECT)
        assert dict(claimed) == claimed_object_after(version, evidence)

    def test_a_second_rewrite_after_a_completion_raises_the_write_ordinal_to_2(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_rewritable(store)
        complete_after_rewrite(store)

        rewrite(store, VERSION, NEWEST_EVIDENCE)

        assert write_attributes_of(raw_item(table))[WRITE_ORDINAL] == 2

    @pytest.mark.parametrize("prepare", IN_FLIGHT_AFTER_A_FINAL_GENERATION)
    @pytest.mark.parametrize("evidence", NEWER_EVIDENCE_SHAPES)
    def test_a_rewrite_is_refused_while_the_generation_is_in_flight_with_older_evidence(
        self,
        table: Table,
        store: DynamoReceiptStore,
        prepare: PrepareObject,
        evidence: WriteEvidence,
    ) -> None:
        prepare(store)
        before = list(stored_items(table))

        rewritten = store.reopen_rewritten(VERSION, evidence)

        assert rewritten is False
        assert list(stored_items(table)) == before


def release_after_a_rewrite(store: DynamoReceiptStore, _: ManualClock) -> None:
    store.release(claim_after_rewrite(store))


def take_over_after_a_rewrite(store: DynamoReceiptStore, clock: ManualClock) -> None:
    claim_after_rewrite(store)
    let_lease_expire(clock)
    acquired_claim(store)


KEEPERS_OF_A_REWRITE_MARK = [
    pytest.param(release_after_a_rewrite, id="a-release"),
    pytest.param(take_over_after_a_rewrite, id="a-takeover"),
]


class TestDynamoWriteEvidenceMark:
    @pytest.mark.parametrize(("evidence", "recorded"), REWRITES_BY_A_NEWER_WRITE)
    def test_a_rewrite_records_exactly_the_evidence_of_the_newer_write_as_the_mark(
        self,
        table: Table,
        store: DynamoReceiptStore,
        evidence: WriteEvidence,
        recorded: EvidencePair,
    ) -> None:
        complete_rewritable(store)

        rewrite(store, VERSION, evidence)

        assert write_attributes_of(raw_item(table)) == expected_mark(recorded, 1)

    @pytest.mark.parametrize("keeper", KEEPERS_OF_A_REWRITE_MARK)
    def test_a_release_or_a_takeover_keeps_the_mark_of_a_rewritten_generation(
        self,
        table: Table,
        clock: ManualClock,
        store: DynamoReceiptStore,
        keeper: Callable[[DynamoReceiptStore, ManualClock], None],
    ) -> None:
        complete_rewritable(store)

        keeper(store, clock)

        assert write_attributes_of(raw_item(table)) == expected_mark(NEWER_PAIR, 1)

    def test_a_completion_without_evidence_after_a_rewrite_keeps_the_mark_of_the_rewrite(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_rewritable(store)
        holder = claim_after_rewrite(store)

        store.complete(holder, receipt_with_evidence())

        assert write_attributes_of(raw_item(table)) == expected_mark(NEWER_PAIR, 1)

    def test_a_completion_without_evidence_after_a_quarantine_reopen_keeps_the_mark(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        complete_marked(store, STORED_PAIR, ReceiptStatus.QUARANTINED)
        store.reopen(VERSION)

        store.complete(
            acquired_claim(store), receipt_with_evidence(status=ReceiptStatus.IGNORED)
        )

        assert write_attributes_of(raw_item(table)) == expected_mark(STORED_PAIR)

    @pytest.mark.parametrize(("evidence", "recorded"), REWRITES_BY_A_NEWER_WRITE)
    def test_a_stale_redelivery_completed_after_a_rewrite_leaves_the_mark_attributes_as_the_rewrite_recorded_them(
        self,
        table: Table,
        store: DynamoReceiptStore,
        evidence: WriteEvidence,
        recorded: EvidencePair,
    ) -> None:
        complete_rewritable(store)
        rewrite(store, VERSION, evidence)

        complete_as_a_stale_redelivery(store)

        assert write_attributes_of(raw_item(table)) == expected_mark(recorded, 1)


class TestDynamoFinalizedAndRefusedClaims:
    @pytest.mark.parametrize(("prepare", "status"), CLAIM_OUTCOMES)
    def test_a_claim_is_one_update_item_whatever_its_outcome(
        self,
        store: DynamoReceiptStore,
        recorded_requests: list[RecordedRequest],
        prepare: PrepareObject,
        status: ClaimStatus,
    ) -> None:
        prepare(store)
        recorded_requests.clear()

        claim = store.claim(VERSION, LEASE)

        parameters = recorded_requests[0].parameters
        assert operations_of(recorded_requests) == [UPDATE_ITEM]
        assert claim.status is status
        assert parameters["ReturnValues"] == "ALL_NEW"
        assert parameters["ReturnValuesOnConditionCheckFailure"] == "ALL_OLD"

    def test_a_finalized_claim_carries_the_receipt_as_the_listing_shows_it(
        self, store: DynamoReceiptStore
    ) -> None:
        version = DESCRIBED_CHECKSUMMED_VERSION
        receipt = intended_receipt_with(STORED_SEQUENCER, STORED_LAST_MODIFIED, version)
        complete_with(store, receipt)

        claim = store.claim(version, LEASE)

        final = final_receipt_of(claim)
        assert claim.status is ClaimStatus.FINALIZED
        assert final == replace(receipt, completed_at=START)
        assert [final] == listed_receipts_of(store)
        assert version_last_modified_of(final.version) == STORED_LAST_MODIFIED
        assert final.version.sequencer == version.sequencer

    def test_a_finalized_claim_of_an_item_stored_before_write_evidence_carries_none(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        version = version_numbered(0)
        table.put_item(Item=listed_item())

        claim = store.claim(version, LEASE)

        stamped = Receipt(version, ReceiptStatus.COMMITTED, completed_at=START)
        assert claim == Claim.finalized(version, final_receipt=stamped)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_finalized_claim_after_a_rewrite_carries_the_new_evidence_and_the_ordinal(
        self, store: DynamoReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_rewritable(store, VERSION, status)
        complete_after_rewrite(store, VERSION, status)

        claim = store.claim(VERSION, LEASE)

        expected = replace(
            receipt_after_rewrite(status), completed_at=START, write_ordinal=1
        )
        assert claim.status is ClaimStatus.FINALIZED
        assert final_receipt_of(claim) == expected

    @pytest.mark.parametrize("status", LIVE_LEASE_STATUSES)
    @pytest.mark.parametrize("unread", UNREAD_ATTRIBUTES_OF_A_BUSY_ITEM)
    def test_a_claim_refused_by_a_live_lease_is_busy_whatever_else_the_item_holds(
        self,
        table: Table,
        store: DynamoReceiptStore,
        status: ReceiptStatus,
        unread: dict[str, TableAttributeValueTypeDef],
    ) -> None:
        hold_lease(store)
        table.put_item(Item={**stored_item(table), "status": status.value, **unread})
        before = list(stored_items(table))

        claim = store.claim(VERSION, LEASE)

        assert claim == Claim.busy(VERSION)
        assert list(stored_items(table)) == before


class TestDynamoStagedIntendedReceiptEvidence:
    @pytest.mark.parametrize(
        ("sequencer", "last_modified", "text", "seconds"), INTENDED_EVIDENCE
    )
    def test_an_intended_receipt_is_staged_with_its_write_evidence(
        self,
        table: Table,
        store: DynamoReceiptStore,
        sequencer: Sequencer | None,
        last_modified: datetime | None,
        text: str | None,
        seconds: Decimal | None,
    ) -> None:
        intended = intended_receipt_with(sequencer, last_modified)

        store.stage(
            acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended
        )

        staged = entry_of(raw_item(table, DESCRIBED_VERSION), INTENDED_RECEIPT)
        assert {
            name: staged.get(name) for name in (WRITE_SEQUENCER, WRITE_LAST_MODIFIED)
        } == {WRITE_SEQUENCER: text, WRITE_LAST_MODIFIED: seconds}
        assert entry_of(staged, "object")[LAST_MODIFIED] == STORED_SECONDS

    def test_an_intended_receipt_is_staged_with_its_write_ordinal(
        self, table: Table, store: DynamoReceiptStore
    ) -> None:
        intended = replace(
            intended_receipt_with(STORED_SEQUENCER, STORED_LAST_MODIFIED),
            write_ordinal=3,
        )

        store.stage(
            acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended
        )

        staged = entry_of(raw_item(table, DESCRIBED_VERSION), INTENDED_RECEIPT)
        assert staged[WRITE_ORDINAL] == 3

    @pytest.mark.parametrize(
        ("sequencer", "last_modified", "text", "seconds"),
        [*INTENDED_EVIDENCE, pytest.param(None, None, None, None, id="no-evidence")],
    )
    def test_an_intended_receipt_comes_back_with_its_write_evidence(
        self,
        store: DynamoReceiptStore,
        clock: ManualClock,
        sequencer: Sequencer | None,
        last_modified: datetime | None,
        text: str | None,
        seconds: Decimal | None,
    ) -> None:
        intended = intended_receipt_with(sequencer, last_modified)
        store.stage(
            acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended
        )
        let_lease_expire(clock)

        claim = acquired_claim(store, DESCRIBED_VERSION)

        returned = intended_receipt_of(claim)
        assert returned == intended
        assert version_last_modified_of(returned.version) == STORED_LAST_MODIFIED

    def test_an_intended_receipt_comes_back_with_its_write_ordinal(
        self, store: DynamoReceiptStore, clock: ManualClock
    ) -> None:
        intended = replace(
            intended_receipt_with(STORED_SEQUENCER, STORED_LAST_MODIFIED),
            write_ordinal=3,
        )
        store.stage(
            acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended
        )
        let_lease_expire(clock)

        claim = acquired_claim(store, DESCRIBED_VERSION)

        assert intended_receipt_of(claim).write_ordinal == 3

    @pytest.mark.parametrize("completed_at", INTENDED_COMPLETION_MOMENTS)
    def test_an_intended_receipt_comes_back_with_its_completion_moment(
        self,
        store: DynamoReceiptStore,
        clock: ManualClock,
        completed_at: datetime | None,
    ) -> None:
        intended = replace(intended_receipt_with(None, None), completed_at=completed_at)
        store.stage(
            acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended
        )
        let_lease_expire(clock)

        claim = acquired_claim(store, DESCRIBED_VERSION)

        returned = intended_receipt_of(claim)
        assert returned.completed_at == completed_at
        assert returned == intended

    def test_completing_a_taken_over_claim_with_its_intended_receipt_keeps_the_write_evidence(
        self, table: Table, store: DynamoReceiptStore, clock: ManualClock
    ) -> None:
        intended = intended_receipt_with(STORED_SEQUENCER, STORED_LAST_MODIFIED)
        store.stage(
            acquired_claim(store, DESCRIBED_VERSION), STAGED_ENVELOPES, intended
        )
        let_lease_expire(clock)
        taker = acquired_claim(store, DESCRIBED_VERSION)

        store.complete(taker, intended_receipt_of(taker))

        item = raw_item(table, DESCRIBED_VERSION)
        assert write_attributes_of(item) == expected_write_attributes(
            STORED_SEQUENCER_TEXT, STORED_SECONDS
        )
        assert item[LAST_MODIFIED] == STORED_SECONDS
        assert listed_receipts_of(store) == [
            replace(intended, completed_at=clock.now())
        ]


class TestDynamoUndecodableWriteEvidence:
    @pytest.mark.parametrize("item", CORRUPT_WRITE_EVIDENCE)
    def test_an_undecodable_listed_item_is_reported_with_its_keys_and_cause(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            listed_receipts_of(store)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("item", CORRUPT_WRITE_EVIDENCE)
    def test_an_undecodable_item_is_reported_when_listing_the_object(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(version_numbered(0).key)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("item", CORRUPT_WRITE_EVIDENCE)
    def test_an_undecodable_item_is_reported_when_claiming_it(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.claim(version_numbered(0), LEASE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("last_modified", CORRUPT_CLAIMED_LAST_MODIFIED)
    def test_an_undecodable_last_modified_of_an_in_flight_version_is_reported(
        self,
        table: Table,
        store: DynamoReceiptStore,
        last_modified: TableAttributeValueTypeDef,
    ) -> None:
        item = expired_claim_item(
            claimedObject={**CLAIMED_VERSION, LAST_MODIFIED: last_modified}
        )
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.receipts_for_object(KEY)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("ordinal", CORRUPT_STORED_ORDINALS)
    def test_an_undecodable_write_ordinal_is_reported_when_taking_over_a_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        ordinal: TableAttributeValueTypeDef,
    ) -> None:
        item = expired_claim_item(writeOrdinal=ordinal)
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.claim(VERSION, LEASE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("member", CORRUPT_INTENDED_MEMBERS)
    def test_an_undecodable_intended_receipt_is_reported_when_taking_over_a_claim(
        self,
        table: Table,
        store: DynamoReceiptStore,
        member: dict[str, TableAttributeValueTypeDef],
    ) -> None:
        item = expired_claim_item(
            intendedReceipt={
                "status": "committed",
                "object": CLAIMED_VERSION,
                **member,
            }
        )
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.claim(VERSION, LEASE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("number", UNREPRESENTABLE_NUMBERS)
    @pytest.mark.parametrize(
        ("item", "version", "replacement"), UNREPRESENTABLE_LAST_MODIFIED
    )
    def test_a_refusal_returning_a_number_no_table_can_hold_is_reported_with_the_keys(
        self,
        table: Table,
        store: DynamoReceiptStore,
        item: StoredItem,
        version: ObjectVersion,
        replacement: Callable[[str], dict[str, object]],
        number: str,
    ) -> None:
        refused = {**wire(item), **replacement(number)}

        with Stubber(table.meta.client) as stubber:
            stubber.add_client_error(
                "update_item", CONDITION_FAILED, modeled_fields={"Item": refused}
            )

            with pytest.raises(StateError) as raised:
                store.claim(version, LEASE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("item", CORRUPT_MARKS)
    def test_an_undecodable_write_evidence_is_reported_when_completing_a_claim(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        version = version_numbered(0)
        table.put_item(Item={**item, "token": OTHER_HOLDER_TOKEN})

        with pytest.raises(StateError) as raised:
            store.complete(
                Claim.acquired(version, OTHER_HOLDER_TOKEN),
                receipt_with_evidence(version=version),
            )

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("item", CORRUPT_MARKS)
    def test_an_undecodable_write_evidence_is_reported_when_rewriting(
        self, table: Table, store: DynamoReceiptStore, item: StoredItem
    ) -> None:
        table.put_item(Item={**item, CLAIMED_OBJECT: CLAIMED_VERSION})

        with pytest.raises(StateError) as raised:
            store.reopen_rewritten(version_numbered(0), NEWER_EVIDENCE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("number", UNREPRESENTABLE_NUMBERS)
    @pytest.mark.parametrize(
        ("item", "version", "replacement"), UNREPRESENTABLE_LAST_MODIFIED
    )
    def test_a_read_returning_a_number_no_table_can_hold_is_reported_with_the_keys_when_completing(
        self,
        table: Table,
        store: DynamoReceiptStore,
        item: StoredItem,
        version: ObjectVersion,
        replacement: Callable[[str], dict[str, object]],
        number: str,
    ) -> None:
        unreadable = {**wire(item), **replacement(number)}

        with Stubber(table.meta.client) as stubber:
            stubber.add_response("get_item", {"Item": unreadable})

            with pytest.raises(StateError) as raised:
                store.complete(
                    Claim.acquired(version, OTHER_HOLDER_TOKEN),
                    receipt_with_evidence(version=version),
                )

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("ordinal", CORRUPT_STORED_ORDINALS)
    def test_an_undecodable_write_ordinal_is_reported_when_rewriting(
        self,
        table: Table,
        store: DynamoReceiptStore,
        ordinal: TableAttributeValueTypeDef,
    ) -> None:
        item = {
            **listed_item(0),
            CLAIMED_OBJECT: CLAIMED_VERSION,
            WRITE_ORDINAL: ordinal,
        }
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.reopen_rewritten(version_numbered(0), NEWER_EVIDENCE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("status", UNREADABLE_STATUSES)
    def test_an_undecodable_status_is_reported_when_rewriting(
        self,
        table: Table,
        store: DynamoReceiptStore,
        status: TableAttributeValueTypeDef,
    ) -> None:
        item = {
            **listed_item(0),
            CLAIMED_OBJECT: CLAIMED_VERSION,
            "status": status,
        }
        table.put_item(Item=item)

        with pytest.raises(StateError) as raised:
            store.reopen_rewritten(version_numbered(0), NEWER_EVIDENCE)

        assert_reported_with_keys_and_cause(raised, item)

    @pytest.mark.parametrize("number", UNREPRESENTABLE_NUMBERS)
    @pytest.mark.parametrize(
        ("item", "version", "replacement"), UNREPRESENTABLE_LAST_MODIFIED
    )
    def test_a_read_returning_a_number_no_table_can_hold_is_reported_with_the_keys_when_rewriting(
        self,
        table: Table,
        store: DynamoReceiptStore,
        item: StoredItem,
        version: ObjectVersion,
        replacement: Callable[[str], dict[str, object]],
        number: str,
    ) -> None:
        unreadable = {**wire(item), **replacement(number)}

        with Stubber(table.meta.client) as stubber:
            stubber.add_response("get_item", {"Item": unreadable})

            with pytest.raises(StateError) as raised:
                store.reopen_rewritten(version, NEWER_EVIDENCE)

        assert_reported_with_keys_and_cause(raised, item)
