import base64
import hashlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import astuple, replace
from datetime import UTC, datetime, timedelta
from itertools import permutations
from zoneinfo import ZoneInfo

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.contract import TableMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    DomainEvent,
    Envelope,
    EnvelopeFactory,
    EventOrigin,
    LayoutViolation,
    ObjectRejected,
    PartitionAvailable,
    RegisteredObject,
)
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    PartitionRef,
    Sequencer,
    TableRef,
    WriteEvidence,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.state import (
    Claim,
    ClaimStatus,
    ObjectReceipts,
    Receipt,
    ReceiptStatus,
)
from crawlio.ports.receipt_store import (
    ReceiptFenced,
    ReceiptStore,
    StagedEnvelopesTooLarge,
)


def full_object_checksum_of(data: bytes) -> ObjectChecksum:
    digest = base64.b64encode(hashlib.sha256(data).digest()).decode()

    return ObjectChecksum(digest, ChecksumType.FULL_OBJECT)


START = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
LEASE = timedelta(minutes=5)
SHORT_LEASE = timedelta(seconds=30)
LONG_LEASE = timedelta(hours=1)
ONE_SECOND = timedelta(seconds=1)
ONE_MILLISECOND = timedelta(milliseconds=1)
ONE_MICROSECOND = timedelta(microseconds=1)
ONE_MINUTE = timedelta(minutes=1)
ONE_HOUR = timedelta(hours=1)
ONE_MONTH = timedelta(days=30)
NEW_YORK = ZoneInfo("America/New_York")
BUCKET = "example-lake"
INVENTORY = TableRef("example_db", "inventory")
RATES = TableRef("example_db", "rates")
INVENTORY_IN_OTHER_DATABASE = TableRef("other_db", "inventory")
PARTITION = PartitionRef(INVENTORY, ("year",), ("2026",))
PARTITION_LOCATION = S3Location(BUCKET, "lake/inventory/year=2026/")
FINGERPRINT = "fingerprint-1"
KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/part-0.parquet")
OTHER_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/part-1.parquet")
VERSION_ID = "3sL4kqtJlcpXroDTDmJ.Ee6g8Zq"
OTHER_VERSION_ID = "9xT2mWqPzLrNvB8cYdFhJ.Ka7Ue"
CHECKSUM = full_object_checksum_of(b"inventory part-0")
OTHER_CHECKSUM = full_object_checksum_of(b"inventory part-1")
VERSION = ObjectVersion(KEY, 1024, "etag-1")
REWRITTEN_VERSION = ObjectVersion(KEY, 2048, "etag-2")
SEQUENCED_VERSION = ObjectVersion(KEY, 1024, "etag-1", "0055AED6DCD90281E5")
RESEQUENCED_VERSION = ObjectVersion(KEY, 1024, "etag-1", "0055AED6DCD90281E6")
QUOTED_VERSION = ObjectVersion(KEY, 1024, '"etag-1"')
OTHER_KEY_VERSION = ObjectVersion(OTHER_KEY, 1024, "etag-1")
NULL_VERSION = ObjectVersion(KEY, 1024, "etag-1", version_id="null")
VERSIONED_VERSION = ObjectVersion(KEY, 1024, "etag-1", version_id=VERSION_ID)
SEQUENCED_VERSIONED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", "0055AED6DCD90281E5", version_id=VERSION_ID
)
RESEQUENCED_VERSIONED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", "0055AED6DCD90281E6", version_id=VERSION_ID
)
OTHER_VERSIONED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", version_id=OTHER_VERSION_ID
)
OTHER_KEY_VERSIONED_VERSION = ObjectVersion(
    OTHER_KEY, 1024, "etag-1", version_id=VERSION_ID
)
CHECKSUMMED_VERSION = ObjectVersion(KEY, 1024, "etag-1", checksum=CHECKSUM)
SEQUENCED_CHECKSUMMED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", "0055AED6DCD90281E5", checksum=CHECKSUM
)
OTHER_CHECKSUMMED_VERSION = ObjectVersion(KEY, 1024, "etag-1", checksum=OTHER_CHECKSUM)
VERSIONED_CHECKSUMMED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", version_id=VERSION_ID, checksum=CHECKSUM
)
FORGED_TOKEN = "forged-token"
ENVELOPE_FACTORY = EnvelopeFactory("example-deployment", "0.1.0")
STORED_SEQUENCER = Sequencer("0055AED6DCD90281E5")
OLDER_SEQUENCER = Sequencer("0055AED6DCD90281E4")
NEWER_SEQUENCER = Sequencer("0055AED6DCD90281E6")
NEWEST_SEQUENCER = Sequencer("0055AED6DCD90281E7")
STORED_LAST_MODIFIED = START - ONE_HOUR
OLDER_LAST_MODIFIED = STORED_LAST_MODIFIED - ONE_SECOND
NEWER_LAST_MODIFIED = STORED_LAST_MODIFIED + ONE_SECOND
NEWEST_LAST_MODIFIED = NEWER_LAST_MODIFIED + ONE_SECOND
FRACTIONAL_LAST_MODIFIED = STORED_LAST_MODIFIED + timedelta(microseconds=123456)
NEWER_EVIDENCE = WriteEvidence(NEWER_SEQUENCER, NEWER_LAST_MODIFIED)
NEWEST_EVIDENCE = WriteEvidence(NEWEST_SEQUENCER, NEWEST_LAST_MODIFIED)
LATEST_SEQUENCER = Sequencer("0055AED6DCD90281E8")
LATEST_LAST_MODIFIED = NEWEST_LAST_MODIFIED + ONE_SECOND
LATEST_EVIDENCE = WriteEvidence(LATEST_SEQUENCER, LATEST_LAST_MODIFIED)
EvidencePair = tuple[Sequencer | None, datetime | None]
NO_EVIDENCE: EvidencePair = (None, None)
OLDER_PAIR: EvidencePair = (OLDER_SEQUENCER, OLDER_LAST_MODIFIED)
STORED_PAIR: EvidencePair = (STORED_SEQUENCER, STORED_LAST_MODIFIED)
NEWER_PAIR: EvidencePair = (NEWER_SEQUENCER, NEWER_LAST_MODIFIED)
NEWEST_PAIR: EvidencePair = (NEWEST_SEQUENCER, NEWEST_LAST_MODIFIED)
DESCRIBED_VERSION = ObjectVersion(
    KEY, 1024, "etag-1", "0055AED6DCD90281E5", last_modified=STORED_LAST_MODIFIED
)
DESCRIBED_CHECKSUMMED_VERSION = ObjectVersion(
    KEY,
    1024,
    "etag-1",
    "0055AED6DCD90281E5",
    checksum=CHECKSUM,
    last_modified=STORED_LAST_MODIFIED,
)

ClaimOperation = Callable[[ReceiptStore, Claim], None]


def wrapped(event: DomainEvent) -> Envelope:
    return ENVELOPE_FACTORY.wrap(
        event, TableMode.ACTIVE, EventOrigin.NOTIFICATION, "correlation-1"
    )


def layout_violation_envelope(number: int) -> Envelope:
    stray_key = ObjectKey(BUCKET, f"lake/inventory/stray-{number}.tmp")

    return wrapped(LayoutViolation(INVENTORY, stray_key, "outside the layout", START))


OBJECT_REJECTED_ENVELOPE = wrapped(
    ObjectRejected(INVENTORY, VERSION, "unreadable footer", START)
)
PARTITION_AVAILABLE_ENVELOPE = wrapped(
    PartitionAvailable(
        PARTITION,
        PARTITION_LOCATION,
        (
            RegisteredObject(VERSION, RecordCount.exact(100)),
            RegisteredObject(OTHER_KEY_VERSION, RecordCount.unknown()),
        ),
        START,
    )
)
STAGED_ENVELOPES = (
    layout_violation_envelope(1),
    OBJECT_REJECTED_ENVELOPE,
    PARTITION_AVAILABLE_ENVELOPE,
)
REPLACEMENT_ENVELOPES = (layout_violation_envelope(2),)

FINAL_RECEIPTS = [
    pytest.param(Receipt(VERSION, status), id=f"{status.value}-without-details")
    for status in ReceiptStatus
    if status.is_final
] + [
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.exact(100),
        ),
        id="committed-with-exact-count",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.estimated(100),
        ),
        id="committed-with-estimated-count",
    ),
    pytest.param(
        Receipt(
            VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            FINGERPRINT,
            RecordCount.unknown(),
        ),
        id="committed-with-unknown-count",
    ),
]
SAME_OBJECT_VERSIONS = [
    pytest.param(
        VERSION, ObjectVersion(KEY, 4096, "etag-1"), id="observed-with-another-size"
    ),
    pytest.param(VERSION, SEQUENCED_VERSION, id="observed-with-a-sequencer"),
    pytest.param(SEQUENCED_VERSION, VERSION, id="observed-without-a-sequencer"),
    pytest.param(
        SEQUENCED_VERSION, RESEQUENCED_VERSION, id="observed-with-another-sequencer"
    ),
    pytest.param(VERSION, NULL_VERSION, id="observed-with-a-null-version-id"),
    pytest.param(NULL_VERSION, VERSION, id="held-with-a-null-version-id"),
    pytest.param(
        VERSIONED_VERSION,
        SEQUENCED_VERSIONED_VERSION,
        id="version-id-observed-with-a-sequencer",
    ),
    pytest.param(
        SEQUENCED_VERSIONED_VERSION,
        VERSIONED_VERSION,
        id="version-id-observed-without-a-sequencer",
    ),
    pytest.param(
        SEQUENCED_VERSIONED_VERSION,
        RESEQUENCED_VERSIONED_VERSION,
        id="version-id-observed-with-another-sequencer",
    ),
    pytest.param(
        VERSIONED_VERSION,
        VERSIONED_CHECKSUMMED_VERSION,
        id="version-id-observed-with-a-checksum",
    ),
    pytest.param(
        VERSIONED_CHECKSUMMED_VERSION,
        VERSIONED_VERSION,
        id="version-id-observed-without-a-checksum",
    ),
    pytest.param(
        CHECKSUMMED_VERSION,
        SEQUENCED_CHECKSUMMED_VERSION,
        id="checksum-observed-with-a-sequencer",
    ),
    pytest.param(
        SEQUENCED_CHECKSUMMED_VERSION,
        CHECKSUMMED_VERSION,
        id="checksum-observed-without-a-sequencer",
    ),
]
QUOTING_VERSIONS = [
    pytest.param(VERSION, QUOTED_VERSION, id="observed-with-a-quoted-etag"),
    pytest.param(QUOTED_VERSION, VERSION, id="held-with-a-quoted-etag"),
]
INDEPENDENT_VERSIONS = [
    pytest.param(REWRITTEN_VERSION, id="another-generation"),
    pytest.param(OTHER_KEY_VERSION, id="another-key"),
    pytest.param(VERSIONED_VERSION, id="the-same-etag-with-a-version-id"),
    pytest.param(CHECKSUMMED_VERSION, id="the-same-etag-with-a-checksum"),
]
SEPARATE_VERSIONS = [
    pytest.param(VERSIONED_VERSION, VERSION, id="version-id-and-etag-only"),
    pytest.param(VERSION, VERSIONED_VERSION, id="etag-only-and-version-id"),
    pytest.param(VERSIONED_VERSION, OTHER_VERSIONED_VERSION, id="two-version-ids"),
    pytest.param(
        VERSIONED_VERSION, OTHER_KEY_VERSIONED_VERSION, id="one-version-id-of-two-keys"
    ),
    pytest.param(CHECKSUMMED_VERSION, VERSION, id="checksum-and-etag-only"),
    pytest.param(CHECKSUMMED_VERSION, OTHER_CHECKSUMMED_VERSION, id="two-checksums"),
    pytest.param(VERSIONED_VERSION, CHECKSUMMED_VERSION, id="version-id-and-checksum"),
]
TYPED_VERSIONS = [
    pytest.param(VERSIONED_VERSION, id="version-id"),
    pytest.param(SEQUENCED_VERSIONED_VERSION, id="version-id-with-a-sequencer"),
    pytest.param(VERSIONED_CHECKSUMMED_VERSION, id="version-id-with-a-checksum"),
    pytest.param(CHECKSUMMED_VERSION, id="checksum"),
    pytest.param(SEQUENCED_CHECKSUMMED_VERSION, id="checksum-with-a-sequencer"),
]


def stage_envelopes(receipt_store: ReceiptStore, claim: Claim) -> None:
    receipt_store.stage(claim, STAGED_ENVELOPES)


def complete_as_committed(receipt_store: ReceiptStore, claim: Claim) -> None:
    receipt_store.complete(claim, Receipt(claim.version, ReceiptStatus.COMMITTED))


def complete_with_receipt_for(version: ObjectVersion) -> ClaimOperation:
    def operation(receipt_store: ReceiptStore, claim: Claim) -> None:
        receipt_store.complete(claim, Receipt(version, ReceiptStatus.COMMITTED))

    return operation


def release_lease(receipt_store: ReceiptStore, claim: Claim) -> None:
    receipt_store.release(claim)


CLAIM_OPERATIONS = [
    pytest.param(stage_envelopes, id="stage"),
    pytest.param(complete_as_committed, id="complete"),
    pytest.param(release_lease, id="release"),
]


def acquired_claim(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    lease: timedelta = LEASE,
) -> Claim:
    claim = receipt_store.claim(version, lease)
    assert claim.status is ClaimStatus.ACQUIRED

    return claim


def finalized_claim(
    receipt_store: ReceiptStore, version: ObjectVersion = VERSION
) -> Claim:
    complete_as_committed(receipt_store, acquired_claim(receipt_store, version))

    return receipt_store.claim(version, LEASE)


def token_of(claim: Claim) -> str:
    assert claim.token is not None

    return claim.token


def claim_with_token_of(holder: Claim, version: ObjectVersion) -> Claim:
    return Claim.acquired(version, token_of(holder))


def let_lease_expire(clock: ManualClock, lease: timedelta = LEASE) -> None:
    clock.advance(lease + ONE_SECOND)


def fall_back_local_time(minute: int, repeat: bool) -> datetime:
    return datetime(2026, 11, 1, 1, minute, tzinfo=NEW_YORK, fold=int(repeat))


def take_over(
    receipt_store: ReceiptStore,
    clock: ManualClock,
    first_version: ObjectVersion = VERSION,
    second_version: ObjectVersion = VERSION,
) -> tuple[Claim, Claim]:
    first_holder = acquired_claim(receipt_store, first_version)
    let_lease_expire(clock)

    return first_holder, acquired_claim(receipt_store, second_version)


def hold_lease(receipt_store: ReceiptStore) -> None:
    acquired_claim(receipt_store)


def finalize_object(receipt_store: ReceiptStore) -> None:
    complete_as_committed(receipt_store, acquired_claim(receipt_store))


CLAIM_PREPARATIONS = [
    pytest.param(hold_lease, id="busy"),
    pytest.param(finalize_object, id="finalized"),
]


def fenced_by(
    operation: ClaimOperation, receipt_store: ReceiptStore, claim: Claim
) -> ReceiptFenced:
    with pytest.raises(ReceiptFenced) as raised:
        operation(receipt_store, claim)

    return raised.value


FINAL_STATUSES = [status for status in ReceiptStatus if status.is_final]
IN_FLIGHT_STATUSES = [status for status in ReceiptStatus if not status.is_final]
STATUSES_OTHER_THAN_QUARANTINED = [
    status for status in FINAL_STATUSES if status is not ReceiptStatus.QUARANTINED
]
EXACT_COUNT = RecordCount.exact(100)
OUTCOMES_OF_A_CHANGED_OR_REMOVED_OBJECT = [
    pytest.param(ReceiptStatus.SUPERSEDED, id="superseded"),
    pytest.param(ReceiptStatus.REMOVED, id="removed"),
]


def version_numbered(number: int) -> ObjectVersion:
    key = ObjectKey(BUCKET, f"lake/inventory/year=2026/part-{number}.parquet")

    return ObjectVersion(key, 1024, "etag-1")


def receipt_with_every_detail(
    status: ReceiptStatus,
    record_count: RecordCount = EXACT_COUNT,
    sequencer: Sequencer | None = None,
    last_modified: datetime | None = None,
) -> Receipt:
    return Receipt(
        VERSION,
        status,
        PARTITION,
        FINGERPRINT,
        record_count,
        INVENTORY,
        sequencer=sequencer,
        last_modified=last_modified,
    )


def receipt_with_evidence(
    sequencer: Sequencer | None = None,
    last_modified: datetime | None = None,
    version: ObjectVersion = VERSION,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
) -> Receipt:
    return Receipt(
        version,
        status,
        table=INVENTORY,
        sequencer=sequencer,
        last_modified=last_modified,
    )


def rewritable_receipt(
    version: ObjectVersion = VERSION, status: ReceiptStatus = ReceiptStatus.COMMITTED
) -> Receipt:
    return receipt_with_evidence(
        STORED_SEQUENCER, STORED_LAST_MODIFIED, version, status
    )


def intended_receipt_for(
    version: ObjectVersion, status: ReceiptStatus = ReceiptStatus.COMMITTED
) -> Receipt:
    return Receipt(version, status, PARTITION, FINGERPRINT, EXACT_COUNT, INVENTORY)


def intended_receipt_of(claim: Claim) -> Receipt:
    assert claim.intended_receipt is not None

    return claim.intended_receipt


def final_receipt_of(claim: Claim) -> Receipt:
    assert claim.final_receipt is not None

    return claim.final_receipt


INTENDED_RECEIPT = intended_receipt_for(VERSION)
REPLACEMENT_INTENDED_RECEIPT = Receipt(
    VERSION,
    ReceiptStatus.IGNORED,
    PARTITION,
    "fingerprint-2",
    RecordCount.estimated(40),
    INVENTORY,
)


def stage_with_intended_receipt(receipt_store: ReceiptStore, claim: Claim) -> None:
    receipt_store.stage(claim, STAGED_ENVELOPES, intended_receipt=INTENDED_RECEIPT)


def stage_intended_receipt_for(version: ObjectVersion) -> ClaimOperation:
    def operation(receipt_store: ReceiptStore, claim: Claim) -> None:
        receipt_store.stage(
            claim, STAGED_ENVELOPES, intended_receipt=intended_receipt_for(version)
        )

    return operation


def restage_omitting_the_intended_receipt(
    receipt_store: ReceiptStore, holder: Claim
) -> None:
    receipt_store.stage(holder, REPLACEMENT_ENVELOPES)


def restage_passing_no_intended_receipt(
    receipt_store: ReceiptStore, holder: Claim
) -> None:
    receipt_store.stage(holder, REPLACEMENT_ENVELOPES, intended_receipt=None)


RESTAGES_WITHOUT_AN_INTENDED_RECEIPT = [
    pytest.param(restage_omitting_the_intended_receipt, id="omitting-it"),
    pytest.param(restage_passing_no_intended_receipt, id="passing-none"),
]


def released_claim(receipt_store: ReceiptStore) -> Claim:
    holder = acquired_claim(receipt_store)
    receipt_store.release(holder)

    return holder


def completed_claim(receipt_store: ReceiptStore) -> Claim:
    holder = acquired_claim(receipt_store)
    complete_as_committed(receipt_store, holder)

    return holder


def busy_claim(receipt_store: ReceiptStore) -> Claim:
    acquired_claim(receipt_store)

    return receipt_store.claim(VERSION, LEASE)


UNHELD_CLAIMS = [
    pytest.param(released_claim, id="released"),
    pytest.param(completed_claim, id="completed"),
    pytest.param(busy_claim, id="busy"),
    pytest.param(finalized_claim, id="finalized"),
]


def complete_for_table(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    table: TableRef | None = INVENTORY,
) -> None:
    holder = acquired_claim(receipt_store, version)
    receipt_store.complete(holder, Receipt(version, status, table=table))


def complete_in_turn(
    receipt_store: ReceiptStore,
    clock: ManualClock,
    versions: Sequence[ObjectVersion],
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    table: TableRef = INVENTORY,
) -> None:
    for version in versions:
        complete_for_table(receipt_store, version, status, table)
        clock.advance(ONE_MINUTE)


def quarantine(receipt_store: ReceiptStore, version: ObjectVersion = VERSION) -> None:
    complete_for_table(receipt_store, version, ReceiptStatus.QUARANTINED)


def listed_receipts(
    receipt_store: ReceiptStore,
    table: TableRef,
    status: ReceiptStatus,
    limit: int | None = None,
) -> list[Receipt]:
    return list(receipt_store.receipts_for_table(table, status, limit))


def listed_versions(
    receipt_store: ReceiptStore,
    table: TableRef,
    status: ReceiptStatus,
    limit: int | None = None,
) -> list[ObjectVersion]:
    return [
        receipt.version
        for receipt in listed_receipts(receipt_store, table, status, limit)
    ]


def listed_in_every_final_status(
    receipt_store: ReceiptStore, table: TableRef = INVENTORY
) -> list[Receipt]:
    return [
        receipt
        for status in FINAL_STATUSES
        for receipt in receipt_store.receipts_for_table(table, status)
    ]


def reopened_versions(
    receipt_store: ReceiptStore, table: TableRef = INVENTORY
) -> tuple[ObjectVersion, ...]:
    return receipt_store.reopened_for_table(table)


def quarantine_and_reopen(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    table: TableRef = INVENTORY,
) -> None:
    complete_for_table(receipt_store, version, ReceiptStatus.QUARANTINED, table)
    receipt_store.reopen(version)


def in_listing_order(versions: Iterable[ObjectVersion]) -> list[ObjectVersion]:
    return sorted(versions, key=lambda version: (version.key.uri, version.generation))


LISTED_RECEIPTS = (
    [
        pytest.param(
            receipt_with_every_detail(status), id=f"{status.value}-with-every-detail"
        )
        for status in FINAL_STATUSES
    ]
    + [
        pytest.param(
            Receipt(VERSION, status, table=INVENTORY),
            id=f"{status.value}-with-only-a-table",
        )
        for status in FINAL_STATUSES
    ]
    + [
        pytest.param(
            receipt_with_every_detail(ReceiptStatus.COMMITTED, count),
            id=f"committed-with-{count.quality.value}-count",
        )
        for count in (RecordCount.estimated(100), RecordCount.unknown())
    ]
    + [
        pytest.param(
            receipt_with_every_detail(
                status,
                sequencer=STORED_SEQUENCER,
                last_modified=STORED_LAST_MODIFIED,
            ),
            id=f"{status.value}-with-a-sequencer-and-a-last-modified",
        )
        for status in FINAL_STATUSES
    ]
    + [
        pytest.param(
            receipt_with_every_detail(
                ReceiptStatus.COMMITTED, sequencer=STORED_SEQUENCER
            ),
            id="committed-with-only-a-sequencer",
        ),
        pytest.param(
            receipt_with_every_detail(
                ReceiptStatus.COMMITTED, last_modified=STORED_LAST_MODIFIED
            ),
            id="committed-with-only-a-last-modified",
        ),
        pytest.param(
            receipt_with_every_detail(
                ReceiptStatus.COMMITTED,
                sequencer=Sequencer("F"),
                last_modified=FRACTIONAL_LAST_MODIFIED.astimezone(NEW_YORK),
            ),
            id="committed-with-a-short-sequencer-and-a-fractional-last-modified",
        ),
    ]
)
STATUS_PAIRS = [
    pytest.param(
        completed, listed, id=f"{completed.value}-is-not-listed-as-{listed.value}"
    )
    for completed in FINAL_STATUSES
    for listed in FINAL_STATUSES
    if completed is not listed
]
RECEIPTS_WITHOUT_A_TABLE = [
    pytest.param(None, id="without-a-partition"),
    pytest.param(PARTITION, id="with-a-partition"),
]
COMPLETION_TIMES_GIVEN_BY_CALLERS = [
    pytest.param(START - ONE_MONTH, id="in-the-past"),
    pytest.param(START + ONE_MONTH, id="in-the-future"),
]
LISTING_LIMITS = [1, 2, 3, 4, 100]
NON_POSITIVE_LIMITS = [0, -1]

InFlightState = Callable[[ReceiptStore, ManualClock, ObjectVersion], None]


def generation_numbered(number: int) -> ObjectVersion:
    return ObjectVersion(KEY, 1024, f"etag-{number}")


def receipts_of_object(
    receipt_store: ReceiptStore, key: ObjectKey = KEY
) -> ObjectReceipts:
    return receipt_store.receipts_for_object(key)


def completed_receipt(
    version: ObjectVersion,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    at: datetime = START,
) -> Receipt:
    return Receipt(version, status, table=INVENTORY, completed_at=at)


def exact_forms(versions: Iterable[ObjectVersion]) -> list[tuple[object, ...]]:
    return [astuple(version) for version in versions]


def evidence_of(receipt: Receipt) -> EvidencePair:
    return (receipt.sequencer, receipt.last_modified)


def final_receipt_in_every_view(receipt_store: ReceiptStore) -> list[Receipt]:
    return [
        final_receipt_of(receipt_store.claim(VERSION, LEASE)),
        *receipts_of_object(receipt_store).final,
        *listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED),
    ]


def ordinal_and_evidence_in_every_view(
    receipt_store: ReceiptStore,
) -> list[tuple[int, EvidencePair]]:
    return [
        (receipt.write_ordinal, evidence_of(receipt))
        for receipt in final_receipt_in_every_view(receipt_store)
    ]


def leave_lease_live(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    acquired_claim(receipt_store, version)


def leave_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    acquired_claim(receipt_store, version)
    let_lease_expire(clock)


def leave_claim_released(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    release_lease(receipt_store, acquired_claim(receipt_store, version))


def leave_staged_with_lease_live(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    stage_envelopes(receipt_store, acquired_claim(receipt_store, version))


def leave_staged_with_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_staged_with_lease_live(receipt_store, clock, version)
    let_lease_expire(clock)


def leave_staged_and_released(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    holder = acquired_claim(receipt_store, version)
    stage_envelopes(receipt_store, holder)
    release_lease(receipt_store, holder)


def leave_quarantine_reopened(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    quarantine(receipt_store, version)
    receipt_store.reopen(version)


def leave_intent_staged_with_lease_live(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    receipt_store.stage(
        acquired_claim(receipt_store, version),
        STAGED_ENVELOPES,
        intended_receipt=intended_receipt_for(version),
    )


def leave_intent_staged_with_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_intent_staged_with_lease_live(receipt_store, clock, version)
    let_lease_expire(clock)


def leave_intent_staged_and_released(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    holder = acquired_claim(receipt_store, version)
    receipt_store.stage(
        holder, STAGED_ENVELOPES, intended_receipt=intended_receipt_for(version)
    )
    release_lease(receipt_store, holder)


LIVE_LEASE = pytest.param(leave_lease_live, id="live-lease")
EXPIRED_LEASE = pytest.param(leave_lease_expired, id="expired-lease")
RELEASED_CLAIM = pytest.param(leave_claim_released, id="released-claim")
STAGED_LIVE_LEASE = pytest.param(
    leave_staged_with_lease_live, id="staged-with-a-live-lease"
)
STAGED_EXPIRED_LEASE = pytest.param(
    leave_staged_with_lease_expired, id="staged-with-an-expired-lease"
)
STAGED_RELEASED_CLAIM = pytest.param(
    leave_staged_and_released, id="staged-and-released"
)
REOPENED_QUARANTINE = pytest.param(leave_quarantine_reopened, id="reopened-quarantine")
HELD_STATES = [LIVE_LEASE, STAGED_LIVE_LEASE]
STAGED_CLAIMABLE_STATES = [STAGED_EXPIRED_LEASE, STAGED_RELEASED_CLAIM]
CLAIMABLE_STATES = [
    EXPIRED_LEASE,
    RELEASED_CLAIM,
    *STAGED_CLAIMABLE_STATES,
    REOPENED_QUARANTINE,
]
IN_FLIGHT_GENERATION_STATES = [*HELD_STATES, *CLAIMABLE_STATES]
INTENT_STAGED_LIVE_LEASE = pytest.param(
    leave_intent_staged_with_lease_live, id="intent-staged-with-a-live-lease"
)
INTENT_STAGED_EXPIRED_LEASE = pytest.param(
    leave_intent_staged_with_lease_expired, id="intent-staged-with-an-expired-lease"
)
INTENT_STAGED_RELEASED_CLAIM = pytest.param(
    leave_intent_staged_and_released, id="intent-staged-and-released"
)
INTENT_STAGED_CLAIMABLE_STATES = [
    INTENT_STAGED_EXPIRED_LEASE,
    INTENT_STAGED_RELEASED_CLAIM,
]
INTENT_STAGED_STATES = [INTENT_STAGED_LIVE_LEASE, *INTENT_STAGED_CLAIMABLE_STATES]
NEVER_REOPENED_STATES = [
    *HELD_STATES,
    EXPIRED_LEASE,
    RELEASED_CLAIM,
    *STAGED_CLAIMABLE_STATES,
    *INTENT_STAGED_STATES,
]


def leave_reopened_and_claimed(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_quarantine_reopened(receipt_store, clock, version)
    acquired_claim(receipt_store, version)


def leave_reopened_and_claimed_with_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_reopened_and_claimed(receipt_store, clock, version)
    let_lease_expire(clock)


def leave_reopened_and_claimed_while_busy(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_reopened_and_claimed(receipt_store, clock, version)
    assert receipt_store.claim(version, LEASE).status is ClaimStatus.BUSY


def leave_reopened_and_released(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_quarantine_reopened(receipt_store, clock, version)
    release_lease(receipt_store, acquired_claim(receipt_store, version))


def leave_reopened_and_staged_with_lease_live(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_quarantine_reopened(receipt_store, clock, version)
    stage_envelopes(receipt_store, acquired_claim(receipt_store, version))


def leave_reopened_and_staged_with_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_reopened_and_staged_with_lease_live(receipt_store, clock, version)
    let_lease_expire(clock)


def leave_reopened_and_staged_and_released(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_quarantine_reopened(receipt_store, clock, version)
    holder = acquired_claim(receipt_store, version)
    stage_envelopes(receipt_store, holder)
    release_lease(receipt_store, holder)


def leave_reopened_and_intent_staged(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_quarantine_reopened(receipt_store, clock, version)
    receipt_store.stage(
        acquired_claim(receipt_store, version),
        STAGED_ENVELOPES,
        intended_receipt=intended_receipt_for(version),
    )


REOPENED_STATES = [
    REOPENED_QUARANTINE,
    pytest.param(leave_reopened_and_claimed, id="reopened-and-claimed"),
    pytest.param(
        leave_reopened_and_claimed_with_lease_expired,
        id="reopened-and-claimed-with-an-expired-lease",
    ),
    pytest.param(
        leave_reopened_and_claimed_while_busy, id="reopened-and-claimed-while-busy"
    ),
    pytest.param(leave_reopened_and_released, id="reopened-and-released"),
    pytest.param(
        leave_reopened_and_staged_with_lease_live,
        id="reopened-and-staged-with-a-live-lease",
    ),
    pytest.param(
        leave_reopened_and_staged_with_lease_expired,
        id="reopened-and-staged-with-an-expired-lease",
    ),
    pytest.param(
        leave_reopened_and_staged_and_released,
        id="reopened-and-staged-and-released",
    ),
    pytest.param(leave_reopened_and_intent_staged, id="reopened-and-intent-staged"),
]
RECEIPT_TABLES = [
    pytest.param(INVENTORY, id="of-the-same-table"),
    pytest.param(RATES, id="of-another-table"),
    pytest.param(None, id="without-a-table"),
]
EVERY_TABLE = [INVENTORY, RATES, INVENTORY_IN_OTHER_DATABASE]
GENERATIONS_OF_ONE_OBJECT = [
    pytest.param(VERSION, REWRITTEN_VERSION, id="two-etags"),
    pytest.param(VERSION, VERSIONED_VERSION, id="etag-and-version-id"),
    pytest.param(VERSIONED_VERSION, OTHER_VERSIONED_VERSION, id="two-version-ids"),
    pytest.param(VERSION, CHECKSUMMED_VERSION, id="etag-and-checksum"),
    pytest.param(CHECKSUMMED_VERSION, OTHER_CHECKSUMMED_VERSION, id="two-checksums"),
    pytest.param(VERSIONED_VERSION, CHECKSUMMED_VERSION, id="version-id-and-checksum"),
]
OTHER_OBJECT_KEYS = [
    pytest.param(OTHER_KEY, id="another-key-in-the-bucket"),
    pytest.param(ObjectKey(BUCKET, f"{KEY.key}.bak"), id="a-key-extending-the-name"),
    pytest.param(
        ObjectKey(BUCKET, KEY.key.removesuffix(".parquet")), id="a-prefix-of-the-name"
    ),
    pytest.param(ObjectKey(BUCKET, KEY.key.upper()), id="the-name-in-another-case"),
    pytest.param(ObjectKey("other-lake", KEY.key), id="the-same-key-in-another-bucket"),
]
LOOK_ALIKE_KEYS = [
    pytest.param(KEY, ObjectKey(BUCKET, f"{KEY.key}/"), id="a-trailing-slash"),
    pytest.param(KEY, ObjectKey(BUCKET, f"{KEY.key} "), id="a-trailing-space"),
    pytest.param(KEY, ObjectKey(BUCKET, f"/{KEY.key}"), id="a-leading-slash"),
    pytest.param(
        KEY,
        ObjectKey(BUCKET, KEY.key.replace("inventory/", "inventory//")),
        id="a-doubled-slash",
    ),
    pytest.param(
        KEY,
        ObjectKey(BUCKET, KEY.key.replace("inventory/", "inventory/./")),
        id="a-dot-segment",
    ),
    pytest.param(
        KEY,
        ObjectKey(BUCKET, KEY.key.replace("lake/", "lake%2F")),
        id="an-encoded-slash",
    ),
    pytest.param(
        ObjectKey(BUCKET, "lake/inventory/part 0.parquet"),
        ObjectKey(BUCKET, "lake/inventory/part+0.parquet"),
        id="a-space-and-a-plus",
    ),
    pytest.param(
        ObjectKey(BUCKET, "lake/inventory/caf\u00e9.parquet"),
        ObjectKey(BUCKET, "lake/inventory/cafe\u0301.parquet"),
        id="composed-and-decomposed-characters",
    ),
]
MANY_GENERATIONS = 60
GIVEN_WRITE_ORDINALS = [
    pytest.param(1, id="one"),
    pytest.param(7, id="seven"),
]
NEWER_EVIDENCE_SHAPES = [
    pytest.param(NEWER_EVIDENCE, id="a-newer-sequencer-and-last-modified"),
    pytest.param(WriteEvidence(NEWER_SEQUENCER), id="a-newer-sequencer-alone"),
    pytest.param(
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        id="a-later-last-modified-alone",
    ),
]
REWRITES = [
    pytest.param(
        rewritable_receipt(), WriteEvidence(NEWER_SEQUENCER), id="a-newer-sequencer"
    ),
    pytest.param(
        rewritable_receipt(),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        id="a-later-last-modified",
    ),
    pytest.param(
        rewritable_receipt(),
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="a-newer-sequencer-with-an-earlier-last-modified",
    ),
    pytest.param(
        receipt_with_evidence(STORED_SEQUENCER),
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="a-newer-sequencer-over-a-receipt-with-only-a-sequencer",
    ),
    pytest.param(
        receipt_with_evidence(last_modified=STORED_LAST_MODIFIED),
        WriteEvidence(OLDER_SEQUENCER, NEWER_LAST_MODIFIED),
        id="a-later-last-modified-over-a-receipt-with-only-a-last-modified",
    ),
    pytest.param(
        receipt_with_evidence(STORED_SEQUENCER, STORED_LAST_MODIFIED),
        WriteEvidence(NEWEST_SEQUENCER),
        id="a-sequencer-several-writes-newer",
    ),
]
NOT_REWRITES = [
    pytest.param(
        rewritable_receipt(), WriteEvidence(STORED_SEQUENCER), id="the-same-sequencer"
    ),
    pytest.param(
        rewritable_receipt(), WriteEvidence(OLDER_SEQUENCER), id="an-older-sequencer"
    ),
    pytest.param(
        rewritable_receipt(),
        WriteEvidence(STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        id="the-same-sequencer-with-a-later-last-modified",
    ),
    pytest.param(
        rewritable_receipt(),
        WriteEvidence(OLDER_SEQUENCER, NEWER_LAST_MODIFIED),
        id="an-older-sequencer-with-a-later-last-modified",
    ),
    pytest.param(
        rewritable_receipt(),
        WriteEvidence(last_modified=STORED_LAST_MODIFIED),
        id="the-same-last-modified",
    ),
    pytest.param(
        rewritable_receipt(),
        WriteEvidence(last_modified=OLDER_LAST_MODIFIED),
        id="an-earlier-last-modified",
    ),
    pytest.param(
        receipt_with_evidence(STORED_SEQUENCER),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        id="a-last-modified-against-a-receipt-with-only-a-sequencer",
    ),
    pytest.param(
        receipt_with_evidence(last_modified=STORED_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER),
        id="a-sequencer-against-a-receipt-with-only-a-last-modified",
    ),
    pytest.param(
        receipt_with_evidence(),
        NEWER_EVIDENCE,
        id="evidence-against-a-receipt-without-any",
    ),
    pytest.param(
        receipt_with_evidence(last_modified=STORED_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="a-newer-sequencer-with-an-earlier-last-modified-against-a-last-modified-only",
    ),
    pytest.param(
        receipt_with_evidence(last_modified=STORED_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER, STORED_LAST_MODIFIED),
        id="a-newer-sequencer-with-the-same-last-modified-against-a-last-modified-only",
    ),
    pytest.param(
        receipt_with_evidence(STORED_SEQUENCER),
        WriteEvidence(OLDER_SEQUENCER, NEWER_LAST_MODIFIED),
        id="an-older-sequencer-with-a-later-last-modified-against-a-sequencer-only",
    ),
    pytest.param(
        receipt_with_evidence(STORED_SEQUENCER),
        WriteEvidence(STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        id="the-same-sequencer-with-a-later-last-modified-against-a-sequencer-only",
    ),
]
REWRITABLE_VERSIONS = [
    pytest.param(VERSION, id="etag"),
    pytest.param(SEQUENCED_VERSION, id="etag-with-a-sequencer"),
    pytest.param(DESCRIBED_VERSION, id="etag-with-a-sequencer-and-a-last-modified"),
    pytest.param(CHECKSUMMED_VERSION, id="checksum"),
    pytest.param(SEQUENCED_CHECKSUMMED_VERSION, id="checksum-with-a-sequencer"),
    pytest.param(
        DESCRIBED_CHECKSUMMED_VERSION,
        id="checksum-with-a-sequencer-and-a-last-modified",
    ),
]
REWRITABLE_SAME_GENERATIONS = [
    pytest.param(
        VERSION, ObjectVersion(KEY, 4096, "etag-1"), id="observed-with-another-size"
    ),
    pytest.param(VERSION, SEQUENCED_VERSION, id="observed-with-a-sequencer"),
    pytest.param(SEQUENCED_VERSION, VERSION, id="observed-without-a-sequencer"),
    pytest.param(
        SEQUENCED_VERSION, RESEQUENCED_VERSION, id="observed-with-another-sequencer"
    ),
    pytest.param(VERSION, NULL_VERSION, id="observed-with-a-null-version-id"),
    pytest.param(NULL_VERSION, VERSION, id="held-with-a-null-version-id"),
    pytest.param(
        CHECKSUMMED_VERSION,
        SEQUENCED_CHECKSUMMED_VERSION,
        id="checksum-observed-with-a-sequencer",
    ),
    pytest.param(
        SEQUENCED_CHECKSUMMED_VERSION,
        CHECKSUMMED_VERSION,
        id="checksum-observed-without-a-sequencer",
    ),
]
VERSION_ID_GENERATIONS = [
    pytest.param(VERSIONED_VERSION, id="version-id"),
    pytest.param(SEQUENCED_VERSIONED_VERSION, id="version-id-with-a-sequencer"),
    pytest.param(VERSIONED_CHECKSUMMED_VERSION, id="version-id-with-a-checksum"),
]
COMPLETIONS_AFTER_A_REWRITE = [
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWER_PAIR,
        NEWER_PAIR,
        id="with-the-evidence-of-the-rewrite",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWEST_PAIR,
        NEWEST_PAIR,
        id="with-later-evidence",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NO_EVIDENCE,
        NEWER_PAIR,
        id="without-evidence",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (NEWER_SEQUENCER, None),
        NEWER_PAIR,
        id="with-only-a-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (None, NEWER_LAST_MODIFIED),
        NEWER_PAIR,
        id="with-only-a-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        STORED_PAIR,
        NEWER_PAIR,
        id="with-the-evidence-of-the-first-receipt",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        OLDER_PAIR,
        NEWER_PAIR,
        id="with-earlier-evidence",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (OLDER_SEQUENCER, None),
        NEWER_PAIR,
        id="with-only-an-older-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (None, OLDER_LAST_MODIFIED),
        NEWER_PAIR,
        id="with-only-an-earlier-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (OLDER_SEQUENCER, NEWEST_LAST_MODIFIED),
        NEWER_PAIR,
        id="with-an-older-sequencer-and-a-later-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (NEWEST_SEQUENCER, OLDER_LAST_MODIFIED),
        (NEWEST_SEQUENCER, OLDER_LAST_MODIFIED),
        id="with-a-newer-sequencer-and-an-earlier-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (NEWEST_SEQUENCER, None),
        (NEWEST_SEQUENCER, None),
        id="with-only-a-newer-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (None, NEWEST_LAST_MODIFIED),
        (None, NEWEST_LAST_MODIFIED),
        id="with-only-a-later-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (NEWER_SEQUENCER, NEWEST_LAST_MODIFIED),
        (NEWER_SEQUENCER, NEWEST_LAST_MODIFIED),
        id="with-the-same-sequencer-and-a-later-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        NEWER_PAIR,
        id="with-the-same-sequencer-and-an-earlier-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        NO_EVIDENCE,
        (NEWER_SEQUENCER, None),
        id="after-a-rewrite-with-only-a-sequencer-without-evidence",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        (NEWER_SEQUENCER, None),
        id="after-a-rewrite-with-only-a-sequencer-with-the-same-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        (None, OLDER_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        id="after-a-rewrite-with-only-a-sequencer-with-an-earlier-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        (None, NEWER_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        id="after-a-rewrite-with-only-a-sequencer-with-a-later-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        STORED_PAIR,
        (NEWER_SEQUENCER, None),
        id="after-a-rewrite-with-only-a-sequencer-with-the-first-receipt",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        NEWER_PAIR,
        NEWER_PAIR,
        id="after-a-rewrite-with-only-a-sequencer-with-the-same-sequencer-and-a-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        NEWEST_PAIR,
        NEWEST_PAIR,
        id="after-a-rewrite-with-only-a-sequencer-with-newer-evidence",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NO_EVIDENCE,
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-without-evidence",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-the-same-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (OLDER_SEQUENCER, None),
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-an-older-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-a-newer-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        STORED_PAIR,
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-the-first-receipt",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NEWER_PAIR,
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-the-same-last-modified-and-a-sequencer-never-gains-the-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-the-first-sequencer-and-the-rewrite-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (OLDER_SEQUENCER, NEWEST_LAST_MODIFIED),
        (None, NEWEST_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-a-later-last-modified-and-a-sequencer-never-gains-the-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        (None, NEWEST_LAST_MODIFIED),
        id="after-a-rewrite-with-only-a-last-modified-with-the-first-sequencer-and-a-later-last-modified",
    ),
    pytest.param(
        (STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        NO_EVIDENCE,
        (NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="after-a-first-receipt-with-a-later-last-modified-than-the-rewrite",
    ),
    pytest.param(
        (STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        (NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="after-a-first-receipt-with-a-later-last-modified-than-the-rewrite-completed-again",
    ),
    pytest.param(
        (STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        (NEWEST_SEQUENCER, OLDER_LAST_MODIFIED),
        (NEWEST_SEQUENCER, OLDER_LAST_MODIFIED),
        id="after-a-first-receipt-with-a-later-last-modified-than-the-rewrite-completed-by-a-newer-sequencer",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        NEWER_EVIDENCE,
        NO_EVIDENCE,
        (None, NEWER_LAST_MODIFIED),
        id="after-a-first-receipt-with-only-a-last-modified-never-gains-the-rewrite-sequencer",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        NEWER_EVIDENCE,
        NO_EVIDENCE,
        NEWER_PAIR,
        id="after-a-first-receipt-with-only-a-sequencer",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        WriteEvidence(NEWER_SEQUENCER),
        (None, NEWER_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        id="after-a-sequencer-only-history-completed-with-a-last-modified",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        (None, NEWER_LAST_MODIFIED),
        id="after-a-last-modified-only-history-completed-with-a-sequencer",
    ),
]
REWRITES_AFTER_A_REWRITE = [
    pytest.param(
        (STORED_SEQUENCER, None),
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        WriteEvidence(NEWEST_SEQUENCER),
        id="a-newer-sequencer-over-a-sequencer-only",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-over-a-last-modified-only",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWER_PAIR,
        WriteEvidence(NEWEST_SEQUENCER, OLDER_LAST_MODIFIED),
        id="a-newer-sequencer-with-an-earlier-last-modified-over-both",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(OLDER_SEQUENCER, NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-with-an-older-sequencer-over-a-last-modified-only",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(OLDER_SEQUENCER, NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-with-an-older-sequencer-over-a-last-modified-only-rewrite",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        WriteEvidence(NEWER_SEQUENCER),
        NEWER_PAIR,
        WriteEvidence(last_modified=NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-over-a-sequencer-only-rewrite-filled-with-a-last-modified",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NEWER_PAIR,
        WriteEvidence(NEWEST_SEQUENCER, NEWEST_LAST_MODIFIED),
        id="a-newer-sequencer-and-last-modified-over-a-last-modified-only-rewrite-completed-with-a-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        (None, NEWEST_LAST_MODIFIED),
        WriteEvidence(last_modified=LATEST_LAST_MODIFIED),
        id="a-later-last-modified-over-a-newer-completion-with-only-a-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWEST_PAIR,
        LATEST_EVIDENCE,
        id="evidence-newer-than-a-completion-that-was-newer-than-the-rewrite",
    ),
]
NOT_REWRITES_AFTER_A_REWRITE = [
    pytest.param(
        (STORED_SEQUENCER, None),
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        WriteEvidence(last_modified=NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-over-a-sequencer-only",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(NEWEST_SEQUENCER),
        id="a-newer-sequencer-over-a-last-modified-only",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(NEWEST_SEQUENCER, OLDER_LAST_MODIFIED),
        id="a-newer-sequencer-with-an-earlier-last-modified-over-a-last-modified-only",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWER_PAIR,
        WriteEvidence(NEWER_SEQUENCER, NEWEST_LAST_MODIFIED),
        id="the-same-sequencer-with-a-later-last-modified-over-both",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWER_PAIR,
        WriteEvidence(STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        id="an-older-sequencer-with-a-later-last-modified-over-both",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWEST_PAIR,
        NEWER_EVIDENCE,
        id="the-evidence-of-the-rewrite-after-a-completion-that-was-newer",
    ),
    pytest.param(
        STORED_PAIR,
        NEWER_EVIDENCE,
        NEWEST_PAIR,
        NEWEST_EVIDENCE,
        id="the-evidence-of-a-completion-that-was-newer-than-the-rewrite",
    ),
    pytest.param(
        (STORED_SEQUENCER, None),
        WriteEvidence(NEWER_SEQUENCER),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-over-a-sequencer-only-rewrite-completed-with-a-last-modified",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (NEWER_SEQUENCER, None),
        WriteEvidence(NEWEST_SEQUENCER),
        id="a-newer-sequencer-over-a-last-modified-only-rewrite-completed-with-a-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        NO_EVIDENCE,
        WriteEvidence(last_modified=NEWEST_LAST_MODIFIED),
        id="a-later-last-modified-over-the-sequencer-only-rewrite-of-the-first-receipt",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NO_EVIDENCE,
        NEWER_EVIDENCE,
        id="the-sequencer-notification-of-a-write-rewritten-by-its-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        NEWER_EVIDENCE,
        id="the-sequencer-notification-of-a-write-rewritten-and-completed-by-its-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER),
        id="the-sequencer-alone-of-a-write-rewritten-and-completed-by-its-last-modified",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        id="the-last-modified-of-a-write-rewritten-and-completed-by-its-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        (NEWER_SEQUENCER, None),
        NEWER_EVIDENCE,
        id="the-notification-of-a-write-rewritten-and-completed-by-its-sequencer",
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NEWER_PAIR,
        WriteEvidence(NEWEST_SEQUENCER),
        id="a-newer-sequencer-over-a-last-modified-only-rewrite-completed-with-the-sequencer-of-the-same-write",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NEWER_PAIR,
        NEWER_EVIDENCE,
        id="the-notification-of-a-write-rewritten-by-its-last-modified-and-completed-with-its-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        NEWER_PAIR,
        WriteEvidence(NEWER_SEQUENCER),
        id="the-sequencer-alone-of-a-write-rewritten-by-its-last-modified-and-completed-with-its-sequencer",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        NEWER_EVIDENCE,
        id="the-notification-of-a-write-rewritten-by-its-last-modified-and-completed-with-the-sequencer-of-an-older-write",
    ),
    pytest.param(
        STORED_PAIR,
        WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        WriteEvidence(NEWER_SEQUENCER),
        id="the-sequencer-alone-of-a-write-rewritten-by-its-last-modified-and-completed-with-the-sequencer-of-an-older-write",
    ),
]
NAMED_DELIVERIES_OF_ONE_WRITE = {
    "the-reconcile": WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
    "the-notification": NEWER_EVIDENCE,
    "the-sequencer-alone": WriteEvidence(NEWER_SEQUENCER),
}
DELIVERIES_OF_ONE_WRITE = list(NAMED_DELIVERIES_OF_ONE_WRITE.values())
EACH_DELIVERY_OF_ONE_WRITE = [
    pytest.param(delivery, id=name)
    for name, delivery in NAMED_DELIVERIES_OF_ONE_WRITE.items()
]
ORDERED_DELIVERIES_OF_ONE_WRITE = [
    pytest.param(
        [NAMED_DELIVERIES_OF_ONE_WRITE[name] for name in names], id="-then-".join(names)
    )
    for names in permutations(NAMED_DELIVERIES_OF_ONE_WRITE)
]
ORDERED_DELIVERIES_OF_ONE_WRITE_STARTING_WITH_THE_RECONCILE = [
    pytest.param(
        [NAMED_DELIVERIES_OF_ONE_WRITE[name] for name in names], id="-then-".join(names)
    )
    for names in permutations(NAMED_DELIVERIES_OF_ONE_WRITE)
    if names[0] == "the-reconcile"
]
ORDERED_DELIVERIES_OF_ONE_WRITE_STARTING_WITH_A_SEQUENCER = [
    pytest.param(
        [NAMED_DELIVERIES_OF_ONE_WRITE[name] for name in names], id="-then-".join(names)
    )
    for names in permutations(NAMED_DELIVERIES_OF_ONE_WRITE)
    if names[0] != "the-reconcile"
]
COMPLETIONS_AFTER_A_QUARANTINE_REOPEN = [
    pytest.param(OLDER_PAIR, STORED_PAIR, id="with-earlier-evidence"),
    pytest.param(NO_EVIDENCE, STORED_PAIR, id="without-evidence"),
    pytest.param(
        (OLDER_SEQUENCER, None), STORED_PAIR, id="with-only-an-older-sequencer"
    ),
    pytest.param(
        (None, OLDER_LAST_MODIFIED),
        STORED_PAIR,
        id="with-only-an-earlier-last-modified",
    ),
    pytest.param(
        (OLDER_SEQUENCER, NEWER_LAST_MODIFIED),
        STORED_PAIR,
        id="with-an-older-sequencer-and-a-later-last-modified",
    ),
    pytest.param(
        (NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        (NEWER_SEQUENCER, OLDER_LAST_MODIFIED),
        id="with-a-newer-sequencer-and-an-earlier-last-modified",
    ),
    pytest.param(
        (None, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="with-only-a-later-last-modified",
    ),
    pytest.param(
        (NEWER_SEQUENCER, None),
        (NEWER_SEQUENCER, None),
        id="with-only-a-newer-sequencer",
    ),
    pytest.param(
        (STORED_SEQUENCER, None), STORED_PAIR, id="with-only-the-stored-sequencer"
    ),
    pytest.param(
        (None, STORED_LAST_MODIFIED),
        STORED_PAIR,
        id="with-only-the-stored-last-modified",
    ),
    pytest.param(
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        id="with-the-stored-sequencer-and-a-later-last-modified",
    ),
    pytest.param(
        (STORED_SEQUENCER, OLDER_LAST_MODIFIED),
        STORED_PAIR,
        id="with-the-stored-sequencer-and-an-earlier-last-modified",
    ),
    pytest.param(NEWER_PAIR, NEWER_PAIR, id="with-newer-evidence"),
]
EVIDENCE_QUARANTINED_AFTER_A_REWRITE = [
    pytest.param(NEWER_PAIR, id="the-evidence-of-the-rewrite"),
    pytest.param(NEWEST_PAIR, id="evidence-newer-than-the-rewrite"),
]
COMPLETIONS_BY_A_TAKEOVER_AFTER_A_REWRITE = [
    pytest.param(NO_EVIDENCE, NEWER_PAIR, id="without-evidence"),
    pytest.param(STORED_PAIR, NEWER_PAIR, id="with-the-evidence-of-the-first-receipt"),
    pytest.param(OLDER_PAIR, NEWER_PAIR, id="with-earlier-evidence"),
    pytest.param(NEWER_PAIR, NEWER_PAIR, id="with-the-evidence-of-the-rewrite"),
    pytest.param(NEWEST_PAIR, NEWEST_PAIR, id="with-later-evidence"),
]
COMPLETIONS_BY_A_TAKEOVER_AFTER_A_LAST_MODIFIED_ONLY_REWRITE = [
    pytest.param(
        (STORED_SEQUENCER, NEWER_LAST_MODIFIED),
        (None, NEWER_LAST_MODIFIED),
        id="with-the-first-sequencer-and-the-last-modified-of-the-rewrite",
    ),
    pytest.param(
        (STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        (None, NEWEST_LAST_MODIFIED),
        id="with-the-first-sequencer-and-a-later-last-modified",
    ),
    pytest.param(
        NEWER_PAIR,
        (None, NEWER_LAST_MODIFIED),
        id="with-the-evidence-of-the-write-of-the-rewrite",
    ),
    pytest.param(NO_EVIDENCE, (None, NEWER_LAST_MODIFIED), id="without-evidence"),
    pytest.param(
        STORED_PAIR,
        (None, NEWER_LAST_MODIFIED),
        id="with-the-evidence-of-the-first-receipt",
    ),
    pytest.param(
        (None, NEWEST_LAST_MODIFIED),
        (None, NEWEST_LAST_MODIFIED),
        id="with-only-a-later-last-modified",
    ),
    pytest.param(
        (NEWEST_SEQUENCER, None),
        (None, NEWER_LAST_MODIFIED),
        id="with-only-a-newer-sequencer",
    ),
]
CANONICAL_NEWER_SEQUENCER = "0" * 16 + "55AED6DCD90281E6"
FORMS_OF_THE_NEWER_SEQUENCER = [
    pytest.param(
        Sequencer("55aed6dcd90281e6"),
        Sequencer("0055AED6DCD90281E6"),
        id="lowercase-without-padding-then-padded-uppercase",
    ),
    pytest.param(
        Sequencer("0055AED6DCD90281E6"),
        Sequencer("55aed6dcd90281e6"),
        id="padded-uppercase-then-lowercase-without-padding",
    ),
    pytest.param(
        Sequencer("0" * 20 + "55AED6DCD90281E6"),
        Sequencer("55AED6DCD90281E6"),
        id="padded-beyond-the-width-then-unpadded",
    ),
]
FILLS_OF_A_LAST_MODIFIED_BY_THE_SAME_WRITE = [
    pytest.param(
        None,
        NEWER_LAST_MODIFIED,
        id="a-sequencer-alone-rewritten-then-completed-with-the-last-modified",
    ),
    pytest.param(
        NEWER_LAST_MODIFIED,
        None,
        id="a-sequencer-and-last-modified-rewritten-then-completed-with-the-sequencer-alone",
    ),
]
SEQUENCER_WIDTHS = [
    pytest.param(
        Sequencer("F"), Sequencer("10"), True, id="a-longer-sequencer-over-a-shorter"
    ),
    pytest.param(
        Sequencer("10"), Sequencer("F"), False, id="a-shorter-sequencer-over-a-longer"
    ),
    pytest.param(
        Sequencer("0055AED6DCD90281E5"),
        Sequencer("55aed6dcd90281e5"),
        False,
        id="the-same-sequencer-in-lowercase-without-padding",
    ),
    pytest.param(
        Sequencer("0055AED6DCD90281E5"),
        Sequencer("55aed6dcd90281e6"),
        True,
        id="a-newer-sequencer-in-lowercase-without-padding",
    ),
    pytest.param(
        Sequencer("0"), Sequencer("1"), True, id="the-smallest-sequencer-and-the-next"
    ),
    pytest.param(
        Sequencer("F" * 32),
        Sequencer("F" * 31),
        False,
        id="the-widest-sequencer-over-a-narrower",
    ),
]
LAST_MODIFIED_INSTANTS = [
    pytest.param(
        FRACTIONAL_LAST_MODIFIED + ONE_MICROSECOND, True, id="a-microsecond-later"
    ),
    pytest.param(
        FRACTIONAL_LAST_MODIFIED - ONE_MICROSECOND, False, id="a-microsecond-earlier"
    ),
    pytest.param(
        FRACTIONAL_LAST_MODIFIED.astimezone(NEW_YORK),
        False,
        id="the-same-instant-in-another-zone",
    ),
    pytest.param(
        (FRACTIONAL_LAST_MODIFIED + ONE_MICROSECOND).astimezone(NEW_YORK),
        True,
        id="a-microsecond-later-in-another-zone",
    ),
]


def complete_rewritable(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
) -> None:
    receipt_store.complete(
        acquired_claim(receipt_store, version), rewritable_receipt(version, status)
    )


def receipt_after_rewrite(
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    evidence: WriteEvidence = NEWER_EVIDENCE,
    version: ObjectVersion = VERSION,
) -> Receipt:
    return receipt_with_evidence(
        evidence.sequencer, evidence.last_modified, version, status
    )


def sequencer_text_of(evidence: WriteEvidence) -> str | None:
    if evidence.sequencer is None:
        return None

    return evidence.sequencer.value


def version_rewritten_by(
    version: ObjectVersion, evidence: WriteEvidence
) -> ObjectVersion:
    return replace(
        version,
        sequencer=sequencer_text_of(evidence),
        last_modified=evidence.last_modified,
    )


def rewrite(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    evidence: WriteEvidence = NEWER_EVIDENCE,
) -> None:
    assert receipt_store.reopen_rewritten(version, evidence) is True


def claim_after_rewrite(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    evidence: WriteEvidence = NEWER_EVIDENCE,
) -> Claim:
    rewrite(receipt_store, version, evidence)

    return acquired_claim(receipt_store, version)


def complete_after_rewrite(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
    evidence: WriteEvidence = NEWER_EVIDENCE,
) -> None:
    holder = claim_after_rewrite(receipt_store, version, evidence)
    receipt_store.complete(holder, receipt_after_rewrite(status, evidence, version))


def complete_before_and_after_a_rewrite(
    receipt_store: ReceiptStore,
    first: EvidencePair,
    evidence: WriteEvidence,
    completed: EvidencePair,
) -> None:
    receipt_store.complete(acquired_claim(receipt_store), receipt_with_evidence(*first))
    holder = claim_after_rewrite(receipt_store, VERSION, evidence)
    receipt_store.complete(holder, receipt_with_evidence(*completed))


def complete_as_a_stale_redelivery(
    receipt_store: ReceiptStore,
    version: ObjectVersion = VERSION,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
) -> None:
    holder = acquired_claim(receipt_store, version)
    receipt_store.complete(holder, rewritable_receipt(version, status))


def leave_completed_once(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version)


def leave_completed_after_a_rewrite(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version)
    clock.advance(ONE_MINUTE)
    complete_after_rewrite(receipt_store, version)


def leave_completed_after_two_rewrites(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_completed_after_a_rewrite(receipt_store, clock, version)
    clock.advance(ONE_MINUTE)
    complete_after_rewrite(receipt_store, version, evidence=NEWEST_EVIDENCE)


def leave_completed_after_a_quarantine_reopen(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version, ReceiptStatus.QUARANTINED)
    receipt_store.reopen(version)
    clock.advance(ONE_MINUTE)
    receipt_store.complete(
        acquired_claim(receipt_store, version),
        rewritable_receipt(version, ReceiptStatus.IGNORED),
    )


def leave_completed_after_a_rewrite_and_a_quarantine_reopen(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version)
    clock.advance(ONE_MINUTE)
    complete_after_rewrite(receipt_store, version, ReceiptStatus.QUARANTINED)
    receipt_store.reopen(version)
    clock.advance(ONE_MINUTE)
    receipt_store.complete(
        acquired_claim(receipt_store, version),
        receipt_after_rewrite(ReceiptStatus.IGNORED, version=version),
    )


def leave_completed_as_a_stale_redelivery(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version)
    clock.advance(ONE_MINUTE)
    rewrite(receipt_store, version)
    clock.advance(ONE_MINUTE)
    complete_as_a_stale_redelivery(receipt_store, version)


def leave_completed_as_a_stale_redelivery_after_a_quarantine_reopen(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version)
    clock.advance(ONE_MINUTE)
    complete_after_rewrite(receipt_store, version, ReceiptStatus.QUARANTINED)
    receipt_store.reopen(version)
    clock.advance(ONE_MINUTE)
    complete_as_a_stale_redelivery(receipt_store, version, ReceiptStatus.IGNORED)


COMPLETED_ONCE = pytest.param(leave_completed_once, 0, id="completed-once")
COMPLETED_AFTER_A_REWRITE = pytest.param(
    leave_completed_after_a_rewrite, 1, id="completed-after-a-rewrite"
)
COMPLETED_AFTER_TWO_REWRITES = pytest.param(
    leave_completed_after_two_rewrites, 2, id="completed-after-two-rewrites"
)
COMPLETED_AFTER_A_QUARANTINE_REOPEN = pytest.param(
    leave_completed_after_a_quarantine_reopen,
    0,
    id="completed-after-a-quarantine-reopen",
)
COMPLETED_AFTER_A_REWRITE_AND_A_QUARANTINE_REOPEN = pytest.param(
    leave_completed_after_a_rewrite_and_a_quarantine_reopen,
    1,
    id="completed-after-a-rewrite-and-a-quarantine-reopen",
)
COMPLETED_AS_A_STALE_REDELIVERY = pytest.param(
    leave_completed_as_a_stale_redelivery,
    1,
    id="completed-as-a-stale-redelivery",
)
COMPLETED_AS_A_STALE_REDELIVERY_AFTER_A_QUARANTINE_REOPEN = pytest.param(
    leave_completed_as_a_stale_redelivery_after_a_quarantine_reopen,
    1,
    id="completed-as-a-stale-redelivery-after-a-quarantine-reopen",
)
FINAL_HISTORIES = [
    COMPLETED_ONCE,
    COMPLETED_AFTER_A_REWRITE,
    COMPLETED_AFTER_TWO_REWRITES,
    COMPLETED_AFTER_A_QUARANTINE_REOPEN,
    COMPLETED_AFTER_A_REWRITE_AND_A_QUARANTINE_REOPEN,
    COMPLETED_AS_A_STALE_REDELIVERY,
    COMPLETED_AS_A_STALE_REDELIVERY_AFTER_A_QUARANTINE_REOPEN,
]


def leave_rewritten(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    complete_rewritable(receipt_store, version)
    rewrite(receipt_store, version)


def leave_rewritten_and_claimed(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_rewritten(receipt_store, clock, version)
    acquired_claim(receipt_store, version)


def leave_rewritten_and_claimed_with_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_rewritten_and_claimed(receipt_store, clock, version)
    let_lease_expire(clock)


def leave_rewritten_and_released(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_rewritten(receipt_store, clock, version)
    release_lease(receipt_store, acquired_claim(receipt_store, version))


def leave_rewritten_and_staged_with_lease_live(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_rewritten(receipt_store, clock, version)
    stage_envelopes(receipt_store, acquired_claim(receipt_store, version))


def leave_rewritten_and_staged_with_lease_expired(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_rewritten_and_staged_with_lease_live(receipt_store, clock, version)
    let_lease_expire(clock)


def leave_rewritten_and_intent_staged(
    receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
) -> None:
    leave_rewritten(receipt_store, clock, version)
    receipt_store.stage(
        acquired_claim(receipt_store, version),
        STAGED_ENVELOPES,
        intended_receipt=intended_receipt_for(version),
    )


REWRITTEN = pytest.param(leave_rewritten, id="rewritten")
REWRITTEN_AND_CLAIMED = pytest.param(
    leave_rewritten_and_claimed, id="rewritten-and-claimed"
)
REWRITTEN_AND_CLAIMED_WITH_LEASE_EXPIRED = pytest.param(
    leave_rewritten_and_claimed_with_lease_expired,
    id="rewritten-and-claimed-with-an-expired-lease",
)
REWRITTEN_AND_RELEASED = pytest.param(
    leave_rewritten_and_released, id="rewritten-and-released"
)
REWRITTEN_AND_STAGED_WITH_LEASE_LIVE = pytest.param(
    leave_rewritten_and_staged_with_lease_live,
    id="rewritten-and-staged-with-a-live-lease",
)
REWRITTEN_AND_STAGED_WITH_LEASE_EXPIRED = pytest.param(
    leave_rewritten_and_staged_with_lease_expired,
    id="rewritten-and-staged-with-an-expired-lease",
)
REWRITTEN_AND_INTENT_STAGED = pytest.param(
    leave_rewritten_and_intent_staged, id="rewritten-and-intent-staged"
)
CLAIMABLE_REWRITTEN_STATES = [
    REWRITTEN,
    REWRITTEN_AND_CLAIMED_WITH_LEASE_EXPIRED,
    REWRITTEN_AND_RELEASED,
    REWRITTEN_AND_STAGED_WITH_LEASE_EXPIRED,
]
REWRITTEN_STATES = [
    *CLAIMABLE_REWRITTEN_STATES,
    REWRITTEN_AND_CLAIMED,
    REWRITTEN_AND_STAGED_WITH_LEASE_LIVE,
    REWRITTEN_AND_INTENT_STAGED,
]
ANY_IN_FLIGHT_STATES = [
    *IN_FLIGHT_GENERATION_STATES,
    *INTENT_STAGED_STATES,
    *REWRITTEN_STATES,
]
HELD_BY_ANY_WRITE_STATES = [
    *HELD_STATES,
    INTENT_STAGED_LIVE_LEASE,
    REWRITTEN_AND_CLAIMED,
    REWRITTEN_AND_STAGED_WITH_LEASE_LIVE,
    REWRITTEN_AND_INTENT_STAGED,
]
STAGING_BEFORE_COMPLETION = [
    pytest.param(stage_envelopes, id="envelopes"),
    pytest.param(stage_with_intended_receipt, id="envelopes-and-an-intended-receipt"),
]


class ReceiptStoreContract:
    @pytest.fixture
    def clock(self) -> ManualClock:
        return ManualClock(START)

    @pytest.fixture
    def receipt_store(self, clock: ManualClock) -> ReceiptStore:
        raise NotImplementedError

    def envelopes_too_large_to_stage(self) -> tuple[Envelope, ...]:
        raise NotImplementedError

    def refused_staging(
        self, receipt_store: ReceiptStore, holder: Claim
    ) -> StagedEnvelopesTooLarge:
        with pytest.raises(StagedEnvelopesTooLarge) as raised:
            receipt_store.stage(holder, self.envelopes_too_large_to_stage())

        return raised.value

    def refused_staging_of_intended_receipt(
        self, receipt_store: ReceiptStore, holder: Claim, intended_receipt: Receipt
    ) -> StagedEnvelopesTooLarge:
        with pytest.raises(StagedEnvelopesTooLarge) as raised:
            receipt_store.stage(
                holder,
                self.envelopes_too_large_to_stage(),
                intended_receipt=intended_receipt,
            )

        return raised.value

    def test_first_claim_is_acquired(self, receipt_store: ReceiptStore) -> None:
        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_first_claim_has_a_usable_token(self, receipt_store: ReceiptStore) -> None:
        claim = receipt_store.claim(VERSION, LEASE)

        assert token_of(claim).strip()

    def test_first_claim_has_nothing_pending(self, receipt_store: ReceiptStore) -> None:
        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()

    def test_first_claim_names_the_version_it_was_made_for(
        self, receipt_store: ReceiptStore
    ) -> None:
        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.version == VERSION

    @pytest.mark.parametrize(
        "elapsed",
        [
            pytest.param(timedelta(0), id="immediately"),
            pytest.param(LEASE - ONE_SECOND, id="just-before-the-lease-end"),
            pytest.param(LEASE, id="exactly-at-the-lease-end"),
        ],
    )
    def test_claim_while_the_lease_is_live_is_busy(
        self, receipt_store: ReceiptStore, clock: ManualClock, elapsed: timedelta
    ) -> None:
        acquired_claim(receipt_store)
        clock.advance(elapsed)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_busy_claim_has_no_token(self, receipt_store: ReceiptStore) -> None:
        acquired_claim(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.token is None

    def test_busy_claim_names_the_version_it_was_made_for(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.version == VERSION

    def test_first_claim_keeps_the_sequencer_it_was_observed_with(
        self, receipt_store: ReceiptStore
    ) -> None:
        claim = receipt_store.claim(SEQUENCED_VERSION, LEASE)

        assert claim.version.sequencer == SEQUENCED_VERSION.sequencer

    @pytest.mark.parametrize("prepare", CLAIM_PREPARATIONS)
    def test_later_claim_keeps_the_sequencer_it_was_observed_with(
        self, receipt_store: ReceiptStore, prepare: Callable[[ReceiptStore], None]
    ) -> None:
        prepare(receipt_store)

        claim = receipt_store.claim(RESEQUENCED_VERSION, LEASE)

        assert claim.version.sequencer == RESEQUENCED_VERSION.sequencer

    def test_claim_after_the_lease_expired_is_acquired(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version == VERSION

    def test_claim_after_the_lease_expired_has_a_new_token(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)

        assert token_of(second_holder).strip()
        assert token_of(second_holder) != token_of(first_holder)

    def test_claim_after_the_lease_expired_has_nothing_pending(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        _, second_holder = take_over(receipt_store, clock)

        assert second_holder.pending == ()

    def test_lease_is_as_short_as_requested(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store, lease=SHORT_LEASE)
        let_lease_expire(clock, SHORT_LEASE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_lease_is_as_long_as_requested(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store, lease=LONG_LEASE)
        let_lease_expire(clock, LEASE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_a_lease_is_still_live_at_the_instant_it_ends(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store)
        clock.advance(LEASE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_a_lease_is_over_a_millisecond_after_it_ends(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store)
        clock.advance(LEASE + ONE_MILLISECOND)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_lease_of_a_takeover_runs_from_the_takeover(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        take_over(receipt_store, clock)
        clock.advance(LEASE - ONE_SECOND)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_a_lease_expires_after_real_time_when_the_local_clock_repeats(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        clock.set(fall_back_local_time(30, repeat=False))
        acquired_claim(receipt_store)
        clock.set(fall_back_local_time(20, repeat=True))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_a_lease_that_ends_after_the_local_clock_repeats_expires_in_real_time(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        clock.set(fall_back_local_time(58, repeat=False))
        acquired_claim(receipt_store)
        clock.set(fall_back_local_time(10, repeat=True))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_a_lease_still_holds_when_the_local_clock_repeats_within_its_real_time(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        clock.set(fall_back_local_time(58, repeat=False))
        acquired_claim(receipt_store)
        clock.set(fall_back_local_time(2, repeat=True))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_stale_holder_is_fenced_after_a_takeover(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock)

        fenced = fenced_by(operation, receipt_store, first_holder)

        assert fenced.version == VERSION

    def test_fencing_names_the_object_and_generation_but_never_a_token(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)

        message = str(fenced_by(release_lease, receipt_store, first_holder))

        assert VERSION.key.uri in message
        assert VERSION.generation in message
        assert token_of(first_holder) not in message
        assert token_of(second_holder) not in message

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_stale_holder_leaves_the_new_holders_lease_untouched(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock)
        fenced_by(operation, receipt_store, first_holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_new_holder_can_still_complete_after_a_stale_attempt(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)
        fenced_by(operation, receipt_store, first_holder)

        complete_as_committed(receipt_store, second_holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_stale_holder_cannot_stage_envelopes_for_the_new_holder(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)
        fenced_by(stage_envelopes, receipt_store, first_holder)
        receipt_store.release(second_holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_stale_holder_is_fenced_after_a_takeover_observed_with_another_sequencer(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock, held, observed)

        fenced = fenced_by(operation, receipt_store, first_holder)

        assert fenced.version.sequencer == held.sequencer

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_new_holder_observed_with_another_sequencer_can_still_complete_after_a_stale_attempt(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock, held, observed)
        fenced_by(operation, receipt_store, first_holder)

        complete_as_committed(receipt_store, second_holder)

        assert receipt_store.claim(held, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_stale_holder_is_fenced_with_the_version_it_held_after_a_takeover(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock, held, observed)

        fenced = fenced_by(operation, receipt_store, first_holder)

        assert fenced.version.size == held.size

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_new_holder_can_complete_with_a_claim_observed_as_the_held_version(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        _, second_holder = take_over(receipt_store, clock, held, observed)

        complete_as_committed(receipt_store, claim_with_token_of(second_holder, held))

        assert receipt_store.claim(held, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_stale_holder_leaves_the_new_holders_staged_envelopes_untouched(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)
        receipt_store.stage(second_holder, REPLACEMENT_ENVELOPES)
        fenced_by(operation, receipt_store, first_holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_token_is_spent_once_the_lease_is_released(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        released = acquired_claim(receipt_store)
        receipt_store.release(released)

        fenced = fenced_by(operation, receipt_store, released)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_released_claim_leaves_the_object_claimable_with_nothing_staged(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        released = acquired_claim(receipt_store)
        receipt_store.release(released)
        fenced_by(operation, receipt_store, released)

        claim = acquired_claim(receipt_store)

        assert claim.pending == ()

    def test_holder_can_still_complete_after_its_lease_expired_unclaimed(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        let_lease_expire(clock)

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("receipt", FINAL_RECEIPTS)
    def test_completed_object_is_finalized(
        self, receipt_store: ReceiptStore, receipt: Receipt
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("status", OUTCOMES_OF_A_CHANGED_OR_REMOVED_OBJECT)
    def test_object_completed_as_changed_or_removed_is_finalized(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store), Receipt(VERSION, status, table=INVENTORY)
        )

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("status", OUTCOMES_OF_A_CHANGED_OR_REMOVED_OBJECT)
    def test_object_completed_as_changed_or_removed_is_listed_under_that_status_only(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        receipt = Receipt(VERSION, status, table=INVENTORY)
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        stored = replace(receipt, completed_at=START)

        assert listed_receipts(receipt_store, INVENTORY, status) == [stored]
        assert listed_in_every_final_status(receipt_store) == [stored]

    def test_finalized_claim_names_the_version_it_was_made_for(
        self, receipt_store: ReceiptStore
    ) -> None:
        claim = finalized_claim(receipt_store)

        assert claim.version == VERSION

    @pytest.mark.parametrize(
        "elapsed",
        [
            pytest.param(timedelta(0), id="immediately"),
            pytest.param(LEASE + ONE_SECOND, id="after-the-lease"),
            pytest.param(ONE_MONTH, id="a-month-later"),
        ],
    )
    def test_completed_object_stays_finalized_whatever_the_time(
        self, receipt_store: ReceiptStore, clock: ManualClock, elapsed: timedelta
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store))
        clock.advance(elapsed)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_token_is_spent_once_the_object_is_completed(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        spent = acquired_claim(receipt_store)
        complete_as_committed(receipt_store, spent)

        fenced = fenced_by(operation, receipt_store, spent)

        assert fenced.version == VERSION

    def test_staged_envelopes_come_back_pending_in_order_after_the_lease_expired(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.pending == STAGED_ENVELOPES

    def test_claim_of_a_publishing_object_has_a_new_token(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder = acquired_claim(receipt_store)
        receipt_store.stage(first_holder, STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert token_of(claim) != token_of(first_holder)

    def test_staging_keeps_the_lease_live(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        clock.advance(LEASE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_staging_again_replaces_the_earlier_envelopes(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        receipt_store.stage(holder, REPLACEMENT_ENVELOPES)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == REPLACEMENT_ENVELOPES

    def test_staged_envelopes_do_not_change_when_the_staged_list_is_changed_later(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        staged = list(STAGED_ENVELOPES)
        receipt_store.stage(acquired_claim(receipt_store), staged)
        staged.clear()
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == STAGED_ENVELOPES

    def test_staging_nothing_clears_the_earlier_envelopes(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        receipt_store.stage(holder, ())
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()

    def test_staged_envelopes_stay_pending_until_the_object_is_completed(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        let_lease_expire(clock)
        acquired_claim(receipt_store)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == STAGED_ENVELOPES

    def test_holder_of_staged_envelopes_can_complete(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        let_lease_expire(clock)
        reclaimed = acquired_claim(receipt_store)

        complete_as_committed(receipt_store, reclaimed)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_envelopes_staged_for_one_object_are_not_pending_for_another(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = receipt_store.claim(OTHER_KEY_VERSION, LEASE)

        assert claim.pending == ()

    def test_released_object_can_be_claimed_at_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.release(acquired_claim(receipt_store))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version == VERSION

    def test_released_object_is_claimed_with_a_new_token(
        self, receipt_store: ReceiptStore
    ) -> None:
        released = acquired_claim(receipt_store)
        receipt_store.release(released)

        claim = receipt_store.claim(VERSION, LEASE)

        assert token_of(claim) != token_of(released)

    def test_release_keeps_the_staged_envelopes(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        receipt_store.release(holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == STAGED_ENVELOPES

    def test_released_publishing_object_is_claimed_with_a_new_token_and_its_envelopes(
        self, receipt_store: ReceiptStore
    ) -> None:
        released = acquired_claim(receipt_store)
        receipt_store.stage(released, STAGED_ENVELOPES)
        receipt_store.release(released)

        claim = acquired_claim(receipt_store)

        assert token_of(claim) != token_of(released)
        assert claim.pending == STAGED_ENVELOPES

    def test_release_of_a_processing_object_leaves_nothing_pending(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.release(acquired_claim(receipt_store))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()

    def test_object_claimed_after_a_release_can_be_completed(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.release(acquired_claim(receipt_store))
        reclaimed = acquired_claim(receipt_store)

        complete_as_committed(receipt_store, reclaimed)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_first_claim_has_no_intended_receipt(
        self, receipt_store: ReceiptStore
    ) -> None:
        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.intended_receipt is None

    @pytest.mark.parametrize("state", CLAIMABLE_STATES)
    def test_a_claimable_generation_staged_without_an_intended_receipt_is_claimed_with_none(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        claim = acquired_claim(receipt_store)

        assert claim.intended_receipt is None

    @pytest.mark.parametrize("state", INTENT_STAGED_CLAIMABLE_STATES)
    def test_staged_envelopes_and_intended_receipt_come_back_on_the_next_claim(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.pending == STAGED_ENVELOPES
        assert claim.intended_receipt == INTENDED_RECEIPT

    @pytest.mark.parametrize("receipt", FINAL_RECEIPTS)
    def test_an_intended_receipt_of_any_shape_comes_back_as_it_was_staged(
        self, receipt_store: ReceiptStore, clock: ManualClock, receipt: Receipt
    ) -> None:
        receipt_store.stage(
            acquired_claim(receipt_store), STAGED_ENVELOPES, intended_receipt=receipt
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.intended_receipt == receipt

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_the_intended_receipt_of_a_typed_version_comes_back_with_that_exact_version(
        self, receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
    ) -> None:
        receipt_store.stage(
            acquired_claim(receipt_store, version),
            STAGED_ENVELOPES,
            intended_receipt=intended_receipt_for(version),
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store, version)

        assert exact_forms([intended_receipt_of(claim).version]) == exact_forms(
            [version]
        )

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_an_intended_receipt_of_the_same_generation_observed_with_other_metadata_is_staged(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        receipt_store.stage(
            acquired_claim(receipt_store, held),
            STAGED_ENVELOPES,
            intended_receipt=intended_receipt_for(observed),
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store, held)

        assert exact_forms([intended_receipt_of(claim).version]) == exact_forms(
            [observed]
        )

    def test_staging_an_intended_receipt_keeps_the_lease_live(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        stage_with_intended_receipt(receipt_store, acquired_claim(receipt_store))
        clock.advance(LEASE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_a_busy_claim_of_a_generation_staged_with_an_intended_receipt_carries_none(
        self, receipt_store: ReceiptStore
    ) -> None:
        stage_with_intended_receipt(receipt_store, acquired_claim(receipt_store))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY
        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_a_finalized_claim_of_a_generation_staged_with_an_intended_receipt_carries_none(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage_with_intended_receipt(receipt_store, holder)
        complete_as_committed(receipt_store, holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED
        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_staging_again_replaces_the_earlier_envelopes_and_intended_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage_with_intended_receipt(receipt_store, holder)
        receipt_store.stage(
            holder,
            REPLACEMENT_ENVELOPES,
            intended_receipt=REPLACEMENT_INTENDED_RECEIPT,
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES
        assert claim.intended_receipt == REPLACEMENT_INTENDED_RECEIPT

    @pytest.mark.parametrize("restage", RESTAGES_WITHOUT_AN_INTENDED_RECEIPT)
    def test_staging_again_without_an_intended_receipt_clears_it_and_keeps_the_new_envelopes(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        restage: ClaimOperation,
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage_with_intended_receipt(receipt_store, holder)
        restage(receipt_store, holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES
        assert claim.intended_receipt is None

    def test_staging_again_with_an_intended_receipt_adds_it_to_envelopes_staged_without_one(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        receipt_store.stage(
            holder, REPLACEMENT_ENVELOPES, intended_receipt=INTENDED_RECEIPT
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES
        assert claim.intended_receipt == INTENDED_RECEIPT

    def test_staging_no_envelopes_with_an_intended_receipt_clears_the_envelopes_and_keeps_the_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        receipt_store.stage(holder, (), intended_receipt=INTENDED_RECEIPT)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == ()
        assert claim.intended_receipt == INTENDED_RECEIPT

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_an_intended_receipt_of_another_generation_is_fenced(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)

        fenced = fenced_by(stage_intended_receipt_for(other), receipt_store, holder)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_refused_intended_receipt_leaves_the_lease_untouched(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(stage_intended_receipt_for(other), receipt_store, holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_refused_intended_receipt_stages_nothing(
        self, receipt_store: ReceiptStore, clock: ManualClock, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(stage_intended_receipt_for(other), receipt_store, holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == ()
        assert claim.intended_receipt is None

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_refused_intended_receipt_keeps_the_envelopes_and_intended_receipt_staged_before(
        self, receipt_store: ReceiptStore, clock: ManualClock, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(
            holder,
            REPLACEMENT_ENVELOPES,
            intended_receipt=REPLACEMENT_INTENDED_RECEIPT,
        )
        fenced_by(stage_intended_receipt_for(other), receipt_store, holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES
        assert claim.intended_receipt == REPLACEMENT_INTENDED_RECEIPT

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_holder_can_still_stage_its_intended_receipt_after_one_for_another_generation_was_refused(
        self, receipt_store: ReceiptStore, clock: ManualClock, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(stage_intended_receipt_for(other), receipt_store, holder)

        stage_with_intended_receipt(receipt_store, holder)

        let_lease_expire(clock)
        assert acquired_claim(receipt_store).intended_receipt == INTENDED_RECEIPT

    def test_stale_holder_staging_an_intended_receipt_is_fenced(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock)

        fenced = fenced_by(stage_with_intended_receipt, receipt_store, first_holder)

        assert fenced.version == VERSION

    def test_stale_holder_cannot_stage_an_intended_receipt_for_the_new_holder(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)
        fenced_by(stage_with_intended_receipt, receipt_store, first_holder)
        receipt_store.release(second_holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_stale_holder_leaves_the_new_holders_intended_receipt_untouched(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)
        receipt_store.stage(
            second_holder,
            REPLACEMENT_ENVELOPES,
            intended_receipt=REPLACEMENT_INTENDED_RECEIPT,
        )
        fenced_by(stage_with_intended_receipt, receipt_store, first_holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES
        assert claim.intended_receipt == REPLACEMENT_INTENDED_RECEIPT

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_refused_operation_of_a_stale_holder_leaves_the_new_holders_intended_receipt_staged(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        first_holder, second_holder = take_over(receipt_store, clock)
        stage_with_intended_receipt(receipt_store, second_holder)
        fenced_by(operation, receipt_store, first_holder)
        receipt_store.release(second_holder)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES
        assert claim.intended_receipt == INTENDED_RECEIPT

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_receipt_refused_for_another_version_keeps_the_envelopes_and_intended_receipt_staged(
        self, receipt_store: ReceiptStore, clock: ManualClock, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage_with_intended_receipt(receipt_store, holder)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES
        assert claim.intended_receipt == INTENDED_RECEIPT

    @pytest.mark.parametrize("unheld", UNHELD_CLAIMS)
    def test_a_claim_that_is_not_held_cannot_stage_an_intended_receipt(
        self, receipt_store: ReceiptStore, unheld: Callable[[ReceiptStore], Claim]
    ) -> None:
        claim = unheld(receipt_store)

        fenced = fenced_by(stage_with_intended_receipt, receipt_store, claim)

        assert fenced.version == VERSION

    def test_a_released_claim_staging_an_intended_receipt_stages_nothing(
        self, receipt_store: ReceiptStore
    ) -> None:
        released = released_claim(receipt_store)
        fenced_by(stage_with_intended_receipt, receipt_store, released)

        claim = acquired_claim(receipt_store)

        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_a_reopened_object_is_claimed_with_no_envelopes_and_no_intended_receipt(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage_with_intended_receipt(receipt_store, holder)
        receipt_store.complete(
            holder, Receipt(VERSION, ReceiptStatus.QUARANTINED, table=INVENTORY)
        )
        receipt_store.reopen(VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_a_resumed_claim_completes_with_its_intended_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        leave_intent_staged_with_lease_expired(receipt_store, clock, VERSION)
        resumed = acquired_claim(receipt_store)

        receipt_store.complete(resumed, intended_receipt_of(resumed))

        assert listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED) == [
            replace(INTENDED_RECEIPT, completed_at=clock.now())
        ]

    @pytest.mark.parametrize("state", INTENT_STAGED_STATES)
    def test_a_generation_staged_with_an_intended_receipt_is_reported_in_flight_without_a_final_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(VERSION,))

    @pytest.mark.parametrize("state", INTENT_STAGED_STATES)
    def test_an_object_staged_with_an_intended_receipt_is_not_listed(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        assert listed_in_every_final_status(receipt_store) == []

    @pytest.mark.parametrize("state", INTENT_STAGED_CLAIMABLE_STATES)
    def test_reading_the_receipts_of_an_object_leaves_the_intended_receipt_staged(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipts_of_object(receipt_store)

        claim = acquired_claim(receipt_store)

        assert claim.intended_receipt == INTENDED_RECEIPT

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_busy_claim_is_fenced(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        acquired_claim(receipt_store)
        busy = receipt_store.claim(VERSION, LEASE)

        fenced = fenced_by(operation, receipt_store, busy)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_busy_claim_leaves_the_holders_lease_untouched(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        acquired_claim(receipt_store)
        busy = receipt_store.claim(VERSION, LEASE)
        fenced_by(operation, receipt_store, busy)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_finalized_claim_is_fenced(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        finalized = finalized_claim(receipt_store)

        fenced = fenced_by(operation, receipt_store, finalized)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_finalized_claim_leaves_the_object_finalized(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        finalized = finalized_claim(receipt_store)
        fenced_by(operation, receipt_store, finalized)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_forged_token_is_fenced(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        acquired_claim(receipt_store)
        forged = Claim.acquired(VERSION, FORGED_TOKEN)

        fenced = fenced_by(operation, receipt_store, forged)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_forged_token_leaves_the_holders_lease_untouched(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        acquired_claim(receipt_store)
        fenced_by(operation, receipt_store, Claim.acquired(VERSION, FORGED_TOKEN))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_fencing_carries_the_sequencer_of_the_refused_claim(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        acquired_claim(receipt_store)
        forged = Claim.acquired(SEQUENCED_VERSION, FORGED_TOKEN)

        fenced = fenced_by(operation, receipt_store, forged)

        assert fenced.version.sequencer == SEQUENCED_VERSION.sequencer

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_token_for_an_object_nobody_claimed_is_fenced(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        forged = Claim.acquired(VERSION, FORGED_TOKEN)

        fenced = fenced_by(operation, receipt_store, forged)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_claim_for_another_version_carrying_the_holders_token_is_fenced(
        self,
        receipt_store: ReceiptStore,
        operation: ClaimOperation,
        other: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store)

        fenced = fenced_by(operation, receipt_store, claim_with_token_of(holder, other))

        assert fenced.version == other

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_claim_for_another_version_leaves_the_holders_lease_untouched(
        self,
        receipt_store: ReceiptStore,
        operation: ClaimOperation,
        other: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(operation, receipt_store, claim_with_token_of(holder, other))

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_claim_for_another_version_leaves_the_holders_staged_envelopes_untouched(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
        other: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, REPLACEMENT_ENVELOPES)
        fenced_by(operation, receipt_store, claim_with_token_of(holder, other))
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == REPLACEMENT_ENVELOPES

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_holder_can_still_complete_after_a_claim_for_another_version_was_refused(
        self,
        receipt_store: ReceiptStore,
        operation: ClaimOperation,
        other: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(operation, receipt_store, claim_with_token_of(holder, other))

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_completing_with_a_receipt_for_another_version_is_fenced(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)

        fenced = fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_completing_with_a_receipt_for_another_version_leaves_the_lease_untouched(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_completing_with_a_receipt_for_another_version_keeps_the_staged_envelopes(
        self, receipt_store: ReceiptStore, clock: ManualClock, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_holder_can_still_complete_after_a_receipt_for_another_version_was_refused(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_refused_receipt_for_another_version_leaves_that_version_claimable(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        claim = receipt_store.claim(other, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_receipt_observed_with_another_sequencer_completes_the_held_object(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)

        receipt_store.complete(holder, Receipt(observed, ReceiptStatus.COMMITTED))

        assert receipt_store.claim(held, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_claim_observed_with_another_sequencer_can_complete_the_held_object(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)

        complete_as_committed(receipt_store, claim_with_token_of(holder, observed))

        assert receipt_store.claim(held, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_claim_observed_with_another_sequencer_can_stage_for_the_held_object(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)
        stage_envelopes(receipt_store, claim_with_token_of(holder, observed))
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store, held)

        assert claim.pending == STAGED_ENVELOPES

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_claim_observed_with_another_sequencer_can_release_the_held_object(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)
        release_lease(receipt_store, claim_with_token_of(holder, observed))

        claim = receipt_store.claim(held, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_completing_one_generation_does_not_finalize_another(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, VERSION))

        claim = receipt_store.claim(REWRITTEN_VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_a_busy_generation_does_not_block_another(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store, VERSION)

        claim = receipt_store.claim(REWRITTEN_VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_a_finalized_generation_stays_finalized_when_another_is_claimed(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, VERSION))
        acquired_claim(receipt_store, REWRITTEN_VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    def test_envelopes_staged_for_one_generation_are_not_pending_for_another(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store, VERSION), STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = receipt_store.claim(REWRITTEN_VERSION, LEASE)

        assert claim.pending == ()

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_an_object_held_under_one_sequencer_is_busy_under_another(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        acquired_claim(receipt_store, held)

        claim = receipt_store.claim(observed, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_an_object_completed_under_one_sequencer_is_finalized_under_another(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, held))

        claim = receipt_store.claim(observed, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_envelopes_staged_under_one_sequencer_are_pending_under_another(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store, held), STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store, observed)

        assert claim.pending == STAGED_ENVELOPES

    @pytest.mark.parametrize(("held", "observed"), QUOTING_VERSIONS)
    def test_an_object_held_under_one_etag_quoting_is_busy_under_another(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        acquired_claim(receipt_store, held)

        claim = receipt_store.claim(observed, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize(("held", "observed"), QUOTING_VERSIONS)
    def test_an_object_completed_under_one_etag_quoting_is_finalized_under_another(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, held))

        claim = receipt_store.claim(observed, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("held", "observed"), QUOTING_VERSIONS)
    def test_a_claim_observed_with_another_etag_quoting_can_complete_the_held_object(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)

        complete_as_committed(receipt_store, claim_with_token_of(holder, observed))

        assert receipt_store.claim(held, LEASE).status is ClaimStatus.FINALIZED

    def test_a_busy_key_does_not_block_another_key(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store, VERSION)

        claim = receipt_store.claim(OTHER_KEY_VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version == OTHER_KEY_VERSION

    def test_completing_one_key_does_not_finalize_another_key(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, VERSION))

        claim = receipt_store.claim(OTHER_KEY_VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_completing_one_key_leaves_a_busy_key_busy(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store, OTHER_KEY_VERSION)
        complete_as_committed(receipt_store, acquired_claim(receipt_store, VERSION))

        claim = receipt_store.claim(OTHER_KEY_VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_a_lease_expiring_for_one_key_leaves_another_key_busy(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store, VERSION, SHORT_LEASE)
        acquired_claim(receipt_store, OTHER_KEY_VERSION, LEASE)
        let_lease_expire(clock, SHORT_LEASE)

        claim = receipt_store.claim(OTHER_KEY_VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_staging_envelopes_too_large_for_the_store_is_refused(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)

        refused = self.refused_staging(receipt_store, holder)

        assert refused.version == VERSION

    def test_a_stale_holder_staging_envelopes_too_large_for_the_store_is_fenced(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock)

        with pytest.raises(ReceiptFenced):
            receipt_store.stage(first_holder, self.envelopes_too_large_to_stage())

    def test_a_finalized_claim_staging_envelopes_too_large_for_the_store_is_fenced(
        self, receipt_store: ReceiptStore
    ) -> None:
        finalized = finalized_claim(receipt_store)

        with pytest.raises(ReceiptFenced):
            receipt_store.stage(finalized, self.envelopes_too_large_to_stage())

    def test_a_refused_stage_carries_the_sequencer_of_the_refused_claim(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store, SEQUENCED_VERSION)

        refused = self.refused_staging(receipt_store, holder)

        assert refused.version.sequencer == SEQUENCED_VERSION.sequencer

    def test_a_refused_stage_leaves_nothing_staged(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        self.refused_staging(receipt_store, holder)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.pending == ()

    def test_a_refused_stage_keeps_the_envelopes_staged_before(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        self.refused_staging(receipt_store, holder)
        let_lease_expire(clock)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == STAGED_ENVELOPES

    def test_a_refused_stage_leaves_the_lease_live(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        self.refused_staging(receipt_store, holder)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_a_holder_refused_a_stage_can_still_complete(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        self.refused_staging(receipt_store, holder)

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_a_holder_refused_a_stage_can_still_release(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        self.refused_staging(receipt_store, holder)

        receipt_store.release(holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.ACQUIRED

    def test_staging_an_intended_receipt_with_envelopes_too_large_for_the_store_is_refused(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)

        refused = self.refused_staging_of_intended_receipt(
            receipt_store, holder, INTENDED_RECEIPT
        )

        assert refused.version == VERSION

    def test_a_stale_holder_staging_an_intended_receipt_with_envelopes_too_large_for_the_store_is_fenced(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock)

        with pytest.raises(ReceiptFenced):
            receipt_store.stage(
                first_holder,
                self.envelopes_too_large_to_stage(),
                intended_receipt=INTENDED_RECEIPT,
            )

    def test_a_refused_stage_of_an_intended_receipt_leaves_nothing_staged(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        self.refused_staging_of_intended_receipt(
            receipt_store, holder, INTENDED_RECEIPT
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_a_refused_stage_of_an_intended_receipt_keeps_the_envelopes_and_intended_receipt_staged_before(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage_with_intended_receipt(receipt_store, holder)
        self.refused_staging_of_intended_receipt(
            receipt_store, holder, REPLACEMENT_INTENDED_RECEIPT
        )
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES
        assert claim.intended_receipt == INTENDED_RECEIPT

    def test_receipts_for_table_returns_an_iterator(
        self, receipt_store: ReceiptStore
    ) -> None:
        listing = receipt_store.receipts_for_table(INVENTORY, ReceiptStatus.COMMITTED)

        assert isinstance(listing, Iterator)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_table_without_receipts_lists_nothing(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        assert listed_receipts(receipt_store, INVENTORY, status) == []

    @pytest.mark.parametrize("receipt", LISTED_RECEIPTS)
    def test_a_completed_receipt_is_listed_with_everything_it_was_completed_with(
        self, receipt_store: ReceiptStore, receipt: Receipt
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        listed = listed_receipts(receipt_store, INVENTORY, receipt.status)

        assert listed == [replace(receipt, completed_at=START)]

    def test_a_listed_receipt_keeps_the_sequencer_it_was_completed_with(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store, SEQUENCED_VERSION)
        completed = Receipt(SEQUENCED_VERSION, ReceiptStatus.COMMITTED, table=INVENTORY)
        receipt_store.complete(holder, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.version.sequencer for receipt in listed] == [
            SEQUENCED_VERSION.sequencer
        ]

    def test_a_listed_receipt_carries_the_store_clock_at_completion(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        clock.advance(ONE_MINUTE)
        complete_for_table(receipt_store)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.completed_at for receipt in listed] == [START + ONE_MINUTE]

    def test_a_listed_receipt_keeps_the_time_of_its_completion(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_for_table(receipt_store)
        clock.advance(ONE_MONTH)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.completed_at for receipt in listed] == [START]

    @pytest.mark.parametrize("given", COMPLETION_TIMES_GIVEN_BY_CALLERS)
    def test_the_store_clock_replaces_a_completion_time_given_by_the_caller(
        self, receipt_store: ReceiptStore, clock: ManualClock, given: datetime
    ) -> None:
        clock.advance(ONE_MINUTE)
        completed = Receipt(
            VERSION, ReceiptStatus.COMMITTED, table=INVENTORY, completed_at=given
        )
        receipt_store.complete(acquired_claim(receipt_store), completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.completed_at for receipt in listed] == [START + ONE_MINUTE]

    def test_receipts_are_listed_newest_completed_first(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        completed_in_turn = [version_numbered(number) for number in (2, 0, 1)]
        complete_in_turn(receipt_store, clock, completed_in_turn)

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [
            version_numbered(1),
            version_numbered(0),
            version_numbered(2),
        ]

    def test_receipts_completed_while_the_local_clock_repeats_are_listed_newest_first(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        clock.set(fall_back_local_time(30, repeat=False))
        complete_for_table(receipt_store, version_numbered(0))
        clock.set(fall_back_local_time(30, repeat=True))
        complete_for_table(receipt_store, version_numbered(1))

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [version_numbered(1), version_numbered(0)]

    def test_a_listed_completion_time_equals_the_utc_instant_whatever_the_local_clock(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_pass = fall_back_local_time(30, repeat=False)
        second_pass = fall_back_local_time(30, repeat=True)
        clock.set(first_pass)
        complete_for_table(receipt_store, version_numbered(0))
        clock.set(second_pass)
        complete_for_table(receipt_store, version_numbered(1))

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.completed_at for receipt in listed] == [
            second_pass.astimezone(UTC),
            first_pass.astimezone(UTC),
        ]

    def test_receipts_completed_a_microsecond_apart_are_listed_newest_first(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_for_table(receipt_store, version_numbered(0))
        clock.advance(ONE_MICROSECOND)
        complete_for_table(receipt_store, version_numbered(1))

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [version_numbered(1), version_numbered(0)]

    def test_receipts_completed_at_the_same_instant_are_all_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        completed = [version_numbered(number) for number in range(3)]
        for version in completed:
            complete_for_table(receipt_store, version)

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert len(listed) == len(completed)
        assert set(listed) == set(completed)

    @pytest.mark.parametrize("limit", [1, 2])
    def test_the_limit_applies_to_receipts_completed_at_the_same_instant(
        self, receipt_store: ReceiptStore, limit: int
    ) -> None:
        for number in range(3):
            complete_for_table(receipt_store, version_numbered(number))

        listed = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.COMMITTED, limit=limit
        )

        assert len(listed) == limit

    def test_receipts_of_every_generation_of_an_object_are_listed(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_in_turn(receipt_store, clock, [VERSION, REWRITTEN_VERSION])

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [REWRITTEN_VERSION, VERSION]

    @pytest.mark.parametrize("limit", LISTING_LIMITS)
    def test_at_most_the_limit_of_newest_receipts_is_listed(
        self, receipt_store: ReceiptStore, clock: ManualClock, limit: int
    ) -> None:
        completed_in_turn = [version_numbered(number) for number in range(3)]
        complete_in_turn(receipt_store, clock, completed_in_turn)

        listed = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.COMMITTED, limit=limit
        )

        assert listed == list(reversed(completed_in_turn))[:limit]

    def test_the_limit_counts_only_receipts_of_the_requested_table_and_status(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        wanted = [version_numbered(0), version_numbered(1)]
        complete_in_turn(receipt_store, clock, wanted)
        complete_in_turn(receipt_store, clock, [version_numbered(2)], table=RATES)
        complete_in_turn(
            receipt_store, clock, [version_numbered(3)], ReceiptStatus.QUARANTINED
        )

        listed = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.COMMITTED, limit=2
        )

        assert listed == list(reversed(wanted))

    @pytest.mark.parametrize("limit", NON_POSITIVE_LIMITS)
    def test_a_limit_below_one_is_refused(
        self, receipt_store: ReceiptStore, limit: int
    ) -> None:
        complete_for_table(receipt_store)

        with pytest.raises(ValueError):
            listed_receipts(
                receipt_store, INVENTORY, ReceiptStatus.COMMITTED, limit=limit
            )

    @pytest.mark.parametrize(("completed", "listed"), STATUS_PAIRS)
    def test_a_receipt_is_not_listed_under_another_status(
        self,
        receipt_store: ReceiptStore,
        completed: ReceiptStatus,
        listed: ReceiptStatus,
    ) -> None:
        complete_for_table(receipt_store, status=completed)

        assert listed_receipts(receipt_store, INVENTORY, listed) == []

    def test_a_receipt_is_not_listed_under_another_table(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_for_table(receipt_store, VERSION, table=INVENTORY)
        complete_for_table(receipt_store, OTHER_KEY_VERSION, table=RATES)

        inventory = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)
        rates = listed_versions(receipt_store, RATES, ReceiptStatus.COMMITTED)

        assert inventory == [VERSION]
        assert rates == [OTHER_KEY_VERSION]

    def test_a_receipt_is_not_listed_under_a_table_of_the_same_name_in_another_database(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_for_table(receipt_store, VERSION, table=INVENTORY)

        listed = listed_receipts(
            receipt_store, INVENTORY_IN_OTHER_DATABASE, ReceiptStatus.COMMITTED
        )

        assert listed == []

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    @pytest.mark.parametrize("partition", RECEIPTS_WITHOUT_A_TABLE)
    def test_a_receipt_completed_without_a_table_is_never_listed(
        self,
        receipt_store: ReceiptStore,
        status: ReceiptStatus,
        partition: PartitionRef | None,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store), Receipt(VERSION, status, partition)
        )

        assert listed_in_every_final_status(receipt_store) == []

    def test_an_object_that_is_still_claimed_is_not_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store)

        assert listed_in_every_final_status(receipt_store) == []

    def test_an_object_with_staged_envelopes_is_not_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)

        assert listed_in_every_final_status(receipt_store) == []

    @pytest.mark.parametrize("status", IN_FLIGHT_STATUSES)
    def test_objects_in_flight_are_not_listed_under_an_in_flight_status(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        acquired_claim(receipt_store, VERSION)
        receipt_store.stage(
            acquired_claim(receipt_store, REWRITTEN_VERSION), STAGED_ENVELOPES
        )

        assert listed_receipts(receipt_store, INVENTORY, status) == []

    def test_reopening_a_quarantined_object_reports_true(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)

        reopened = receipt_store.reopen(VERSION)

        assert reopened is True

    def test_a_reopened_object_can_be_claimed_again(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)
        receipt_store.reopen(VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version == VERSION

    def test_a_reopened_object_is_claimed_with_nothing_pending(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        receipt_store.complete(
            holder, Receipt(VERSION, ReceiptStatus.QUARANTINED, table=INVENTORY)
        )
        receipt_store.reopen(VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()

    def test_a_reopened_object_is_no_longer_listed_as_quarantined(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)
        receipt_store.reopen(VERSION)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.QUARANTINED)

        assert listed == []

    def test_every_listed_quarantined_object_can_be_reopened_while_listing(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantined = [version_numbered(number) for number in range(3)]
        complete_in_turn(receipt_store, clock, quarantined, ReceiptStatus.QUARANTINED)
        listing = receipt_store.receipts_for_table(INVENTORY, ReceiptStatus.QUARANTINED)

        reopened = [receipt_store.reopen(receipt.version) for receipt in listing]

        assert reopened == [True, True, True]
        for version in quarantined:
            assert receipt_store.claim(version, LEASE).status is ClaimStatus.ACQUIRED

    def test_a_reopened_object_can_be_completed_again(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine(receipt_store)
        receipt_store.reopen(VERSION)
        clock.advance(ONE_MINUTE)

        complete_for_table(receipt_store, VERSION, ReceiptStatus.COMMITTED)

        committed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)
        quarantined = listed_receipts(
            receipt_store, INVENTORY, ReceiptStatus.QUARANTINED
        )
        assert [receipt.version for receipt in committed] == [VERSION]
        assert [receipt.completed_at for receipt in committed] == [START + ONE_MINUTE]
        assert quarantined == []
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_the_claim_that_quarantined_an_object_stays_fenced_after_a_reopen(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        spent = acquired_claim(receipt_store)
        receipt_store.complete(
            spent, Receipt(VERSION, ReceiptStatus.QUARANTINED, table=INVENTORY)
        )
        receipt_store.reopen(VERSION)
        acquired_claim(receipt_store)

        fenced = fenced_by(operation, receipt_store, spent)

        assert fenced.version == VERSION

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_quarantined_object_is_reopened_whichever_sequencer_it_is_observed_with(
        self, receipt_store: ReceiptStore, held: ObjectVersion, observed: ObjectVersion
    ) -> None:
        quarantine(receipt_store, held)

        reopened = receipt_store.reopen(observed)

        assert reopened is True
        assert receipt_store.claim(held, LEASE).status is ClaimStatus.ACQUIRED

    def test_reopening_leaves_other_quarantined_objects_quarantined(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_in_turn(
            receipt_store,
            clock,
            [VERSION, OTHER_KEY_VERSION],
            ReceiptStatus.QUARANTINED,
        )

        receipt_store.reopen(VERSION)

        other_claim = receipt_store.claim(OTHER_KEY_VERSION, LEASE)
        other_listed = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.QUARANTINED
        )
        assert other_claim.status is ClaimStatus.FINALIZED
        assert other_listed == [OTHER_KEY_VERSION]

    def test_reopening_an_object_reports_true_only_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)
        receipt_store.reopen(VERSION)

        reopened_again = receipt_store.reopen(VERSION)

        assert reopened_again is False
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.ACQUIRED

    def test_reopening_another_generation_of_a_quarantined_object_reports_false(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store, VERSION)

        reopened = receipt_store.reopen(REWRITTEN_VERSION)

        assert reopened is False
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("status", STATUSES_OTHER_THAN_QUARANTINED)
    def test_reopening_an_object_in_another_final_status_reports_false(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_for_table(receipt_store, status=status)

        reopened = receipt_store.reopen(VERSION)

        assert reopened is False

    @pytest.mark.parametrize("status", STATUSES_OTHER_THAN_QUARANTINED)
    def test_reopening_an_object_in_another_final_status_changes_nothing(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_for_table(receipt_store, status=status)

        receipt_store.reopen(VERSION)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED
        assert listed_versions(receipt_store, INVENTORY, status) == [VERSION]

    def test_reopening_an_object_without_a_receipt_reports_false(
        self, receipt_store: ReceiptStore
    ) -> None:
        reopened = receipt_store.reopen(VERSION)

        assert reopened is False

    def test_reopening_an_object_without_a_receipt_leaves_it_claimable(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.reopen(VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.pending == ()

    def test_reopening_an_object_that_is_still_claimed_reports_false(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store)

        reopened = receipt_store.reopen(VERSION)

        assert reopened is False

    def test_reopening_an_object_that_is_still_claimed_leaves_the_lease_intact(
        self, receipt_store: ReceiptStore
    ) -> None:
        acquired_claim(receipt_store)
        receipt_store.reopen(VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_the_holder_can_still_complete_after_a_reopen_was_refused(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.reopen(VERSION)

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_a_refused_reopen_keeps_the_staged_envelopes(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        receipt_store.reopen(VERSION)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_a_held_version_does_not_block_a_separate_version(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        acquired_claim(receipt_store, first)

        claim = receipt_store.claim(second, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_a_completed_version_does_not_finalize_a_separate_version(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, first))

        claim = receipt_store.claim(second, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_a_finalized_version_stays_finalized_when_a_separate_version_is_claimed(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, first))
        acquired_claim(receipt_store, second)

        claim = receipt_store.claim(first, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_envelopes_staged_for_a_version_are_not_pending_for_a_separate_version(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store, first), STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = receipt_store.claim(second, LEASE)

        assert claim.pending == ()

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize(("held", "other"), SEPARATE_VERSIONS)
    def test_the_token_of_a_version_is_fenced_for_a_separate_version(
        self,
        receipt_store: ReceiptStore,
        operation: ClaimOperation,
        held: ObjectVersion,
        other: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)

        fenced = fenced_by(operation, receipt_store, claim_with_token_of(holder, other))

        assert fenced.version == other

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize(("held", "other"), SEPARATE_VERSIONS)
    def test_a_holder_can_still_complete_after_its_token_was_refused_for_a_separate_version(
        self,
        receipt_store: ReceiptStore,
        operation: ClaimOperation,
        held: ObjectVersion,
        other: ObjectVersion,
    ) -> None:
        holder = acquired_claim(receipt_store, held)
        fenced_by(operation, receipt_store, claim_with_token_of(holder, other))

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(held, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_the_receipts_of_separate_versions_are_listed_separately(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        complete_in_turn(receipt_store, clock, [first, second])

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert listed == [second, first]

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_reopening_a_version_leaves_a_separate_quarantined_version_quarantined(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        complete_in_turn(
            receipt_store, clock, [first, second], ReceiptStatus.QUARANTINED
        )

        reopened = receipt_store.reopen(first)

        second_claim = receipt_store.claim(second, LEASE)
        still_quarantined = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.QUARANTINED
        )
        assert reopened is True
        assert second_claim.status is ClaimStatus.FINALIZED
        assert still_quarantined == [second]

    @pytest.mark.parametrize(("first", "second"), SEPARATE_VERSIONS)
    def test_reopening_a_version_does_not_reopen_a_separate_quarantined_version(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        quarantine(receipt_store, first)

        reopened = receipt_store.reopen(second)

        assert reopened is False
        assert receipt_store.claim(first, LEASE).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_the_first_claim_of_a_typed_version_keeps_its_version_id_and_generation(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        claim = receipt_store.claim(version, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version.version_id == version.version_id
        assert claim.version.generation == version.generation

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_busy_claim_of_a_typed_version_keeps_its_version_id_and_generation(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        acquired_claim(receipt_store, version)

        claim = receipt_store.claim(version, LEASE)

        assert claim.status is ClaimStatus.BUSY
        assert claim.version.version_id == version.version_id
        assert claim.version.generation == version.generation

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_finalized_claim_of_a_typed_version_keeps_its_version_id_and_generation(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        complete_as_committed(receipt_store, acquired_claim(receipt_store, version))

        claim = receipt_store.claim(version, LEASE)

        assert claim.status is ClaimStatus.FINALIZED
        assert claim.version.version_id == version.version_id
        assert claim.version.generation == version.generation

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_staged_envelopes_of_a_typed_version_come_back_pending(
        self, receipt_store: ReceiptStore, clock: ManualClock, version: ObjectVersion
    ) -> None:
        receipt_store.stage(acquired_claim(receipt_store, version), STAGED_ENVELOPES)
        let_lease_expire(clock)

        claim = acquired_claim(receipt_store, version)

        assert claim.pending == STAGED_ENVELOPES
        assert claim.version.version_id == version.version_id

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_released_typed_version_can_be_claimed_at_once(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        release_lease(receipt_store, acquired_claim(receipt_store, version))

        claim = receipt_store.claim(version, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version.version_id == version.version_id

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_stale_holder_of_a_typed_version_is_fenced_after_a_takeover(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
        version: ObjectVersion,
    ) -> None:
        first_holder, _ = take_over(receipt_store, clock, version, version)

        fenced = fenced_by(operation, receipt_store, first_holder)

        assert fenced.version.version_id == version.version_id
        assert fenced.version.generation == version.generation

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_listed_receipt_keeps_the_version_id_and_generation_it_was_completed_with(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        complete_for_table(receipt_store, version)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.version.version_id for receipt in listed] == [
            version.version_id
        ]
        assert [receipt.version.generation for receipt in listed] == [
            version.generation
        ]

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_quarantined_typed_version_is_reopened(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        quarantine(receipt_store, version)

        reopened = receipt_store.reopen(version)

        claim = receipt_store.claim(version, LEASE)
        assert reopened is True
        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version.version_id == version.version_id

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_reopened_typed_version_is_no_longer_listed_as_quarantined(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        quarantine(receipt_store, version)
        receipt_store.reopen(version)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.QUARANTINED)

        assert listed == []

    def test_an_object_nobody_claimed_has_no_receipts(
        self, receipt_store: ReceiptStore
    ) -> None:
        assert receipts_of_object(receipt_store) == ObjectReceipts()

    def test_an_object_nobody_claimed_has_no_receipts_among_claimed_objects(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_in_turn(
            receipt_store, clock, [version_numbered(number) for number in range(1, 4)]
        )
        acquired_claim(receipt_store, version_numbered(4))

        assert receipts_of_object(receipt_store, KEY) == ObjectReceipts()

    @pytest.mark.parametrize("receipt", LISTED_RECEIPTS)
    def test_a_completed_generation_is_reported_final_with_everything_it_was_completed_with(
        self, receipt_store: ReceiptStore, receipt: Receipt
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(final=(replace(receipt, completed_at=START),))

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    @pytest.mark.parametrize("partition", RECEIPTS_WITHOUT_A_TABLE)
    def test_a_receipt_completed_without_a_table_is_still_reported_final(
        self,
        receipt_store: ReceiptStore,
        status: ReceiptStatus,
        partition: PartitionRef | None,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store), Receipt(VERSION, status, partition)
        )

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(Receipt(VERSION, status, partition, completed_at=START),)
        )

    def test_a_receipt_is_reported_whatever_table_it_was_completed_for(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_for_table(receipt_store, generation_numbered(1), table=INVENTORY)
        complete_for_table(receipt_store, generation_numbered(2), table=RATES)

        reported = receipts_of_object(receipt_store)

        assert [receipt.version for receipt in reported.final] == [
            generation_numbered(1),
            generation_numbered(2),
        ]

    @pytest.mark.parametrize("given", COMPLETION_TIMES_GIVEN_BY_CALLERS)
    def test_a_final_receipt_carries_the_store_clock_at_completion(
        self, receipt_store: ReceiptStore, clock: ManualClock, given: datetime
    ) -> None:
        clock.advance(ONE_MINUTE)
        completed = Receipt(
            VERSION, ReceiptStatus.COMMITTED, table=INVENTORY, completed_at=given
        )
        receipt_store.complete(acquired_claim(receipt_store), completed)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(completed_receipt(VERSION, at=START + ONE_MINUTE),)
        )

    def test_a_final_receipt_keeps_the_time_of_its_completion(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_for_table(receipt_store)
        clock.advance(ONE_MONTH)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(final=(completed_receipt(VERSION),))

    def test_final_receipts_are_stamped_as_the_table_listing_stamps_them(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        first_pass = fall_back_local_time(30, repeat=False)
        second_pass = fall_back_local_time(30, repeat=True)
        clock.set(first_pass)
        complete_for_table(receipt_store, generation_numbered(1))
        clock.set(second_pass)
        complete_for_table(
            receipt_store, generation_numbered(2), ReceiptStatus.QUARANTINED
        )

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=tuple(listed_in_every_final_status(receipt_store))
        )
        assert [receipt.completed_at for receipt in reported.final] == [
            first_pass.astimezone(UTC),
            second_pass.astimezone(UTC),
        ]

    def test_final_receipts_completed_a_microsecond_apart_keep_their_own_stamps(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_for_table(receipt_store, generation_numbered(1))
        clock.advance(ONE_MICROSECOND)
        complete_for_table(receipt_store, generation_numbered(2))

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(
                completed_receipt(generation_numbered(1)),
                completed_receipt(generation_numbered(2), at=START + ONE_MICROSECOND),
            )
        )

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    def test_a_final_receipt_keeps_the_typed_version_it_was_completed_with(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        complete_for_table(receipt_store, version)

        reported = receipts_of_object(receipt_store, version.key)

        assert exact_forms(receipt.version for receipt in reported.final) == (
            exact_forms([version])
        )

    def test_a_quarantined_generation_is_reported_final_until_it_is_reopened(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)
        quarantined = receipts_of_object(receipt_store)

        receipt_store.reopen(VERSION)
        reopened = receipts_of_object(receipt_store)

        assert quarantined == ObjectReceipts(
            final=(completed_receipt(VERSION, ReceiptStatus.QUARANTINED),)
        )
        assert reopened == ObjectReceipts(in_flight=(VERSION,))

    def test_a_reopened_generation_completed_again_is_reported_once_with_its_latest_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine(receipt_store)
        receipt_store.reopen(VERSION)
        clock.advance(ONE_MINUTE)
        complete_for_table(receipt_store, VERSION, ReceiptStatus.COMMITTED)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(completed_receipt(VERSION, at=START + ONE_MINUTE),)
        )

    @pytest.mark.parametrize(("first", "second"), GENERATIONS_OF_ONE_OBJECT)
    def test_every_completed_generation_of_an_object_is_reported_once(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        complete_in_turn(receipt_store, clock, [first, second])

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(
                completed_receipt(first),
                completed_receipt(second, at=START + ONE_MINUTE),
            )
        )

    @pytest.mark.parametrize(("first", "second"), GENERATIONS_OF_ONE_OBJECT)
    def test_every_generation_in_flight_is_reported_once(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        acquired_claim(receipt_store, first)
        acquired_claim(receipt_store, second)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(first, second))

    @pytest.mark.parametrize(("first", "second"), GENERATIONS_OF_ONE_OBJECT)
    def test_a_final_generation_and_an_in_flight_generation_are_reported_apart(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        complete_for_table(receipt_store, first)
        acquired_claim(receipt_store, second)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(completed_receipt(first),), in_flight=(second,)
        )

    def test_a_generation_claimed_several_times_is_reported_once(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store)
        let_lease_expire(clock)
        release_lease(receipt_store, acquired_claim(receipt_store))
        acquired_claim(receipt_store)
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.BUSY

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(VERSION,))

    def test_every_generation_of_an_object_is_reported_in_its_own_state(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_for_table(receipt_store, generation_numbered(1))
        quarantine(receipt_store, generation_numbered(2))
        leave_quarantine_reopened(receipt_store, clock, generation_numbered(3))
        leave_claim_released(receipt_store, clock, generation_numbered(4))
        leave_staged_with_lease_expired(receipt_store, clock, generation_numbered(5))
        leave_lease_live(receipt_store, clock, generation_numbered(6))
        leave_staged_with_lease_live(receipt_store, clock, generation_numbered(7))

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(
                completed_receipt(generation_numbered(1)),
                completed_receipt(generation_numbered(2), ReceiptStatus.QUARANTINED),
            ),
            in_flight=tuple(generation_numbered(number) for number in range(3, 8)),
        )

    @pytest.mark.parametrize("state", IN_FLIGHT_GENERATION_STATES)
    def test_a_generation_in_flight_is_reported_without_a_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(VERSION,))

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    @pytest.mark.parametrize("state", IN_FLIGHT_GENERATION_STATES)
    def test_a_generation_in_flight_keeps_the_typed_version_it_was_claimed_with(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        state: InFlightState,
        version: ObjectVersion,
    ) -> None:
        state(receipt_store, clock, version)

        reported = receipts_of_object(receipt_store, version.key)

        assert exact_forms(reported.in_flight) == exact_forms([version])

    @pytest.mark.parametrize("state", IN_FLIGHT_GENERATION_STATES)
    def test_a_generation_in_flight_is_reported_next_to_a_final_generation(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        complete_for_table(receipt_store, REWRITTEN_VERSION)
        state(receipt_store, clock, VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(completed_receipt(REWRITTEN_VERSION),), in_flight=(VERSION,)
        )

    @pytest.mark.parametrize("state", CLAIMABLE_STATES)
    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_the_latest_claim_of_a_generation_decides_the_version_it_is_reported_with(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        state: InFlightState,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        state(receipt_store, clock, held)
        acquired_claim(receipt_store, observed)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([observed])

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_busy_claim_changes_nothing(
        self, receipt_store: ReceiptStore, held: ObjectVersion, observed: ObjectVersion
    ) -> None:
        acquired_claim(receipt_store, held)
        busy = receipt_store.claim(observed, LEASE)

        reported = receipts_of_object(receipt_store, held.key)

        assert busy.status is ClaimStatus.BUSY
        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([held])

    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_finalized_claim_changes_nothing(
        self, receipt_store: ReceiptStore, held: ObjectVersion, observed: ObjectVersion
    ) -> None:
        complete_for_table(receipt_store, held)
        finalized = receipt_store.claim(observed, LEASE)

        reported = receipts_of_object(receipt_store, held.key)

        assert finalized.status is ClaimStatus.FINALIZED
        assert reported == ObjectReceipts(final=(completed_receipt(held),))
        assert exact_forms(receipt.version for receipt in reported.final) == (
            exact_forms([held])
        )

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    @pytest.mark.parametrize(("held", "observed"), SAME_OBJECT_VERSIONS)
    def test_a_refused_operation_of_a_stale_holder_changes_nothing(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
        held: ObjectVersion,
        observed: ObjectVersion,
    ) -> None:
        stale_holder, _ = take_over(receipt_store, clock, held, observed)
        fenced_by(operation, receipt_store, stale_holder)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([observed])

    def test_a_generation_leaves_flight_when_it_is_completed(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)
        complete_as_committed(receipt_store, holder)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(Receipt(VERSION, ReceiptStatus.COMMITTED, completed_at=START),)
        )

    @pytest.mark.parametrize("other_key", OTHER_OBJECT_KEYS)
    def test_the_receipts_of_another_object_are_not_reported(
        self, receipt_store: ReceiptStore, other_key: ObjectKey
    ) -> None:
        other_final = ObjectVersion(other_key, VERSION.size, VERSION.etag)
        other_in_flight = ObjectVersion(
            other_key, REWRITTEN_VERSION.size, REWRITTEN_VERSION.etag
        )
        complete_for_table(receipt_store, VERSION)
        acquired_claim(receipt_store, REWRITTEN_VERSION)
        complete_for_table(receipt_store, other_final)
        acquired_claim(receipt_store, other_in_flight)

        reported = receipts_of_object(receipt_store, KEY)
        other_reported = receipts_of_object(receipt_store, other_key)

        assert reported == ObjectReceipts(
            final=(completed_receipt(VERSION),), in_flight=(REWRITTEN_VERSION,)
        )
        assert other_reported == ObjectReceipts(
            final=(completed_receipt(other_final),), in_flight=(other_in_flight,)
        )

    @pytest.mark.parametrize("state", CLAIMABLE_STATES)
    def test_reading_leaves_a_claimable_generation_claimable(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipts_of_object(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    @pytest.mark.parametrize("state", STAGED_CLAIMABLE_STATES)
    def test_reading_leaves_staged_envelopes_pending(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipts_of_object(receipt_store)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES

    @pytest.mark.parametrize("state", HELD_STATES)
    def test_reading_leaves_a_held_lease_held(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipts_of_object(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_reading_does_not_extend_a_lease(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        acquired_claim(receipt_store)
        clock.advance(LEASE - ONE_SECOND)
        receipts_of_object(receipt_store)
        clock.advance(ONE_SECOND * 2)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED

    def test_the_holder_can_still_complete_after_a_read(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipts_of_object(receipt_store)

        complete_as_committed(receipt_store, holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_the_holder_can_still_stage_after_a_read(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipts_of_object(receipt_store)

        receipt_store.stage(holder, STAGED_ENVELOPES)

        let_lease_expire(clock)
        assert acquired_claim(receipt_store).pending == STAGED_ENVELOPES

    def test_the_holder_can_still_release_after_a_read(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        receipts_of_object(receipt_store)

        receipt_store.release(holder)

        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.ACQUIRED

    def test_reading_leaves_a_finalized_generation_finalized(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_for_table(receipt_store)
        receipts_of_object(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED

    def test_reading_an_unknown_object_does_not_record_it(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipts_of_object(receipt_store)

        claim = acquired_claim(receipt_store)

        assert claim.pending == ()
        assert receipts_of_object(receipt_store) == ObjectReceipts(in_flight=(VERSION,))

    @pytest.mark.parametrize("state", IN_FLIGHT_GENERATION_STATES)
    def test_reading_twice_reports_the_same(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        complete_for_table(receipt_store, REWRITTEN_VERSION)
        state(receipt_store, clock, VERSION)

        first_reading = receipts_of_object(receipt_store)

        assert receipts_of_object(receipt_store) == first_reading

    @pytest.mark.parametrize(("first", "second"), LOOK_ALIKE_KEYS)
    def test_objects_whose_keys_look_alike_are_reported_apart(
        self, receipt_store: ReceiptStore, first: ObjectKey, second: ObjectKey
    ) -> None:
        first_final = ObjectVersion(first, 1024, "etag-1")
        first_in_flight = ObjectVersion(first, 2048, "etag-2")
        second_final = ObjectVersion(second, 1024, "etag-3")
        second_in_flight = ObjectVersion(second, 2048, "etag-4")
        complete_for_table(receipt_store, first_final)
        acquired_claim(receipt_store, first_in_flight)
        complete_for_table(receipt_store, second_final)
        acquired_claim(receipt_store, second_in_flight)

        first_reported = receipts_of_object(receipt_store, first)
        second_reported = receipts_of_object(receipt_store, second)

        assert first_reported == ObjectReceipts(
            final=(completed_receipt(first_final),), in_flight=(first_in_flight,)
        )
        assert second_reported == ObjectReceipts(
            final=(completed_receipt(second_final),), in_flight=(second_in_flight,)
        )

    def test_an_object_with_many_generations_reports_every_one_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        versions = [generation_numbered(number) for number in range(MANY_GENERATIONS)]
        completed = versions[::2]
        in_flight = versions[1::2]
        for version in completed:
            complete_for_table(receipt_store, version)
        for version in in_flight:
            acquired_claim(receipt_store, version)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=tuple(completed_receipt(version) for version in completed),
            in_flight=tuple(in_flight),
        )

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_receipt_refused_for_another_version_leaves_the_claimed_generation_in_flight(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(VERSION,))
        assert exact_forms(reported.in_flight) == exact_forms([VERSION])

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_receipt_refused_for_another_version_does_not_record_that_version(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        holder = acquired_claim(receipt_store)
        fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        reported = receipts_of_object(receipt_store, other.key)

        assert other not in reported.in_flight
        assert other not in [receipt.version for receipt in reported.final]

    def test_reopening_a_generation_nobody_claimed_reports_nothing(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.reopen(VERSION)

        assert receipts_of_object(receipt_store) == ObjectReceipts()

    def test_reopening_another_generation_of_a_quarantined_object_changes_nothing(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store, VERSION)
        receipt_store.reopen(REWRITTEN_VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(
            final=(completed_receipt(VERSION, ReceiptStatus.QUARANTINED),)
        )

    @pytest.mark.parametrize("status", STATUSES_OTHER_THAN_QUARANTINED)
    def test_reopening_a_generation_in_another_final_status_leaves_its_receipt_final(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_for_table(receipt_store, VERSION, status)
        receipt_store.reopen(VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(final=(completed_receipt(VERSION, status),))

    @pytest.mark.parametrize("state", IN_FLIGHT_GENERATION_STATES)
    def test_reopening_a_generation_in_flight_leaves_it_in_flight(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipt_store.reopen(VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(VERSION,))

    def test_reopening_a_generation_twice_reports_it_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)
        receipt_store.reopen(VERSION)
        receipt_store.reopen(VERSION)

        reported = receipts_of_object(receipt_store)

        assert reported == ObjectReceipts(in_flight=(VERSION,))

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_final_receipt_carries_the_version_it_is_listed_with_for_its_table(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held),
            Receipt(completed, ReceiptStatus.COMMITTED, table=INVENTORY),
        )

        reported = receipts_of_object(receipt_store, held.key)
        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert reported == ObjectReceipts(final=tuple(listed))
        assert exact_forms(receipt.version for receipt in reported.final) == (
            exact_forms(receipt.version for receipt in listed)
        )

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_reopened_generation_is_reported_with_the_version_of_its_claim(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held),
            Receipt(completed, ReceiptStatus.QUARANTINED, table=INVENTORY),
        )
        receipt_store.reopen(held)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([held])

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_generation_reopened_with_the_completed_version_is_reported_with_the_version_of_its_claim(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held),
            Receipt(completed, ReceiptStatus.QUARANTINED, table=INVENTORY),
        )
        receipt_store.reopen(completed)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([held])

    def test_a_table_without_reopened_generations_lists_none(
        self, receipt_store: ReceiptStore
    ) -> None:
        assert reopened_versions(receipt_store) == ()

    def test_a_generation_is_listed_for_its_table_after_it_is_reopened(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)

        assert reopened_versions(receipt_store) == (VERSION,)

    @pytest.mark.parametrize("state", REOPENED_STATES)
    def test_a_reopened_generation_stays_listed_until_it_is_completed(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        assert reopened_versions(receipt_store) == (VERSION,)

    @pytest.mark.parametrize("version", TYPED_VERSIONS)
    @pytest.mark.parametrize("state", REOPENED_STATES)
    def test_a_reopened_generation_is_listed_with_the_typed_version_it_is_in_flight_with(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        state: InFlightState,
        version: ObjectVersion,
    ) -> None:
        state(receipt_store, clock, version)

        reopened = reopened_versions(receipt_store)

        reported = receipts_of_object(receipt_store, version.key)
        assert exact_forms(reopened) == exact_forms([version])
        assert exact_forms(reopened) == exact_forms(reported.in_flight)

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_generation_reopened_with_the_completed_version_is_listed_with_the_version_of_its_claim(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held),
            Receipt(completed, ReceiptStatus.QUARANTINED, table=INVENTORY),
        )
        receipt_store.reopen(completed)

        assert exact_forms(reopened_versions(receipt_store)) == exact_forms([held])

    @pytest.mark.parametrize(("first", "second"), SAME_OBJECT_VERSIONS)
    def test_a_reopened_generation_is_listed_with_the_version_of_its_latest_acquired_claim(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        quarantine_and_reopen(receipt_store, first)
        acquired_claim(receipt_store, second)

        assert exact_forms(reopened_versions(receipt_store)) == exact_forms([second])

    @pytest.mark.parametrize(("first", "second"), SAME_OBJECT_VERSIONS)
    def test_a_busy_claim_leaves_a_reopened_generation_listed_with_the_version_of_the_holder(
        self, receipt_store: ReceiptStore, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        quarantine_and_reopen(receipt_store, first)
        acquired_claim(receipt_store, first)

        busy = receipt_store.claim(second, LEASE)

        assert busy.status is ClaimStatus.BUSY
        assert exact_forms(reopened_versions(receipt_store)) == exact_forms([first])

    @pytest.mark.parametrize(("first", "second"), SAME_OBJECT_VERSIONS)
    def test_a_reopened_generation_taken_over_is_listed_with_the_version_of_the_new_holder(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        first: ObjectVersion,
        second: ObjectVersion,
    ) -> None:
        quarantine_and_reopen(receipt_store, first)
        first_holder, _ = take_over(receipt_store, clock, first, second)

        fenced_by(complete_as_committed, receipt_store, first_holder)

        assert exact_forms(reopened_versions(receipt_store)) == exact_forms([second])

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_holder_refused_after_losing_its_lease_leaves_a_reopened_generation_listed(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        quarantine_and_reopen(receipt_store)
        first_holder, _ = take_over(receipt_store, clock)

        fenced_by(operation, receipt_store, first_holder)

        assert reopened_versions(receipt_store) == (VERSION,)

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_the_claim_that_quarantined_a_generation_refused_after_a_reopen_leaves_it_listed(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        spent = acquired_claim(receipt_store)
        receipt_store.complete(
            spent, Receipt(VERSION, ReceiptStatus.QUARANTINED, table=INVENTORY)
        )
        receipt_store.reopen(VERSION)
        acquired_claim(receipt_store)

        fenced_by(operation, receipt_store, spent)

        assert reopened_versions(receipt_store) == (VERSION,)

    def test_a_finalized_claim_of_another_generation_leaves_a_reopened_generation_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)

        claim = finalized_claim(receipt_store, OTHER_KEY_VERSION)

        assert claim.status is ClaimStatus.FINALIZED
        assert reopened_versions(receipt_store) == (VERSION,)

    def test_a_finalized_claim_of_a_quarantined_generation_does_not_list_it(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.FINALIZED
        assert reopened_versions(receipt_store) == ()

    def test_reopened_generations_are_listed_by_uri_then_generation(
        self, receipt_store: ReceiptStore
    ) -> None:
        other_bucket_key = ObjectKey("other-lake", KEY.key)
        reopened_in_turn = [
            ObjectVersion(other_bucket_key, 1024, "etag-1"),
            ObjectVersion(OTHER_KEY, 1024, "etag-2"),
            ObjectVersion(KEY, 1024, "etag-2"),
            ObjectVersion(OTHER_KEY, 1024, "etag-1"),
            ObjectVersion(KEY, 1024, "etag-1"),
        ]
        for version in reopened_in_turn:
            quarantine_and_reopen(receipt_store, version)

        listed = reopened_versions(receipt_store)

        assert listed == (
            ObjectVersion(KEY, 1024, "etag-1"),
            ObjectVersion(KEY, 1024, "etag-2"),
            ObjectVersion(OTHER_KEY, 1024, "etag-1"),
            ObjectVersion(OTHER_KEY, 1024, "etag-2"),
            ObjectVersion(other_bucket_key, 1024, "etag-1"),
        )

    def test_reopened_generations_are_ordered_by_uri_as_text_rather_than_as_numbers(
        self, receipt_store: ReceiptStore
    ) -> None:
        for number in (2, 10, 1):
            quarantine_and_reopen(receipt_store, version_numbered(number))

        listed = reopened_versions(receipt_store)

        assert listed == (
            version_numbered(1),
            version_numbered(10),
            version_numbered(2),
        )

    def test_an_object_with_many_reopened_generations_lists_every_one_once_in_order(
        self, receipt_store: ReceiptStore
    ) -> None:
        versions = [
            generation_numbered(number) for number in reversed(range(MANY_GENERATIONS))
        ]
        for version in versions:
            quarantine_and_reopen(receipt_store, version)

        listed = reopened_versions(receipt_store)

        assert listed == tuple(in_listing_order(versions))

    def test_only_the_reopened_generation_of_a_quarantined_object_is_listed(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_in_turn(
            receipt_store,
            clock,
            [VERSION, REWRITTEN_VERSION],
            ReceiptStatus.QUARANTINED,
        )

        receipt_store.reopen(REWRITTEN_VERSION)

        assert reopened_versions(receipt_store) == (REWRITTEN_VERSION,)

    def test_a_reopened_generation_is_listed_only_for_its_own_table(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store, VERSION, INVENTORY)
        quarantine_and_reopen(receipt_store, OTHER_KEY_VERSION, RATES)

        assert reopened_versions(receipt_store, INVENTORY) == (VERSION,)
        assert reopened_versions(receipt_store, RATES) == (OTHER_KEY_VERSION,)

    def test_a_reopened_generation_is_not_listed_for_a_table_of_the_same_name_in_another_database(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)

        listed = reopened_versions(receipt_store, INVENTORY_IN_OTHER_DATABASE)

        assert listed == ()

    @pytest.mark.parametrize("partition", RECEIPTS_WITHOUT_A_TABLE)
    def test_a_reopened_receipt_without_a_table_is_listed_for_no_table(
        self, receipt_store: ReceiptStore, partition: PartitionRef | None
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store),
            Receipt(VERSION, ReceiptStatus.QUARANTINED, partition),
        )
        receipt_store.reopen(VERSION)

        listed = [reopened_versions(receipt_store, table) for table in EVERY_TABLE]

        assert listed == [(), (), ()]

    @pytest.mark.parametrize("state", NEVER_REOPENED_STATES)
    def test_a_generation_that_was_never_reopened_is_not_listed(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        assert reopened_versions(receipt_store) == ()

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_generation_completed_without_a_reopen_is_not_listed(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_for_table(receipt_store, VERSION, status)

        assert reopened_versions(receipt_store) == ()

    def test_reopening_a_generation_nobody_claimed_lists_nothing(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.reopen(VERSION)

        listed = [reopened_versions(receipt_store, table) for table in EVERY_TABLE]

        assert listed == [(), (), ()]

    def test_reopening_another_generation_of_a_quarantined_object_lists_nothing(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store, VERSION)

        receipt_store.reopen(REWRITTEN_VERSION)

        assert reopened_versions(receipt_store) == ()

    @pytest.mark.parametrize("status", STATUSES_OTHER_THAN_QUARANTINED)
    def test_reopening_a_generation_in_another_final_status_lists_nothing(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_for_table(receipt_store, VERSION, status)

        receipt_store.reopen(VERSION)

        assert reopened_versions(receipt_store) == ()

    @pytest.mark.parametrize("state", NEVER_REOPENED_STATES)
    def test_reopening_a_generation_in_flight_lists_nothing(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        receipt_store.reopen(VERSION)

        assert reopened_versions(receipt_store) == ()

    def test_reopening_a_generation_twice_lists_it_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)

        receipt_store.reopen(VERSION)

        assert reopened_versions(receipt_store) == (VERSION,)

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_reopened_generation_completed_in_any_final_status_is_no_longer_listed(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        quarantine_and_reopen(receipt_store)

        complete_for_table(receipt_store, VERSION, status)

        assert reopened_versions(receipt_store) == ()

    @pytest.mark.parametrize("completed_table", RECEIPT_TABLES)
    def test_a_reopened_generation_completed_for_any_table_is_listed_for_no_table(
        self, receipt_store: ReceiptStore, completed_table: TableRef | None
    ) -> None:
        quarantine_and_reopen(receipt_store)

        complete_for_table(receipt_store, VERSION, table=completed_table)

        listed = [reopened_versions(receipt_store, table) for table in EVERY_TABLE]
        assert listed == [(), (), ()]

    def test_a_reopened_generation_staged_and_then_completed_is_no_longer_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)
        holder = acquired_claim(receipt_store)
        receipt_store.stage(holder, STAGED_ENVELOPES)

        receipt_store.complete(
            holder, Receipt(VERSION, ReceiptStatus.COMMITTED, table=INVENTORY)
        )

        assert reopened_versions(receipt_store) == ()

    def test_a_reopened_generation_completed_quarantined_again_is_listed_as_quarantined_again(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)

        complete_for_table(receipt_store, VERSION, ReceiptStatus.QUARANTINED)

        quarantined = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.QUARANTINED
        )
        assert quarantined == [VERSION]
        assert reopened_versions(receipt_store) == ()

    def test_completing_one_reopened_generation_leaves_the_others_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        for number in range(3):
            quarantine_and_reopen(receipt_store, version_numbered(number))

        complete_for_table(receipt_store, version_numbered(1))

        assert reopened_versions(receipt_store) == (
            version_numbered(0),
            version_numbered(2),
        )

    def test_a_generation_reopened_again_after_it_was_quarantined_again_is_listed_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)
        complete_for_table(receipt_store, VERSION, ReceiptStatus.QUARANTINED)

        receipt_store.reopen(VERSION)

        quarantined = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.QUARANTINED
        )
        assert reopened_versions(receipt_store) == (VERSION,)
        assert quarantined == []

    def test_a_generation_quarantined_again_for_another_table_is_reopened_for_that_table(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store, VERSION, INVENTORY)
        complete_for_table(receipt_store, VERSION, ReceiptStatus.QUARANTINED, RATES)

        receipt_store.reopen(VERSION)

        assert reopened_versions(receipt_store, RATES) == (VERSION,)
        assert reopened_versions(receipt_store, INVENTORY) == ()

    @pytest.mark.parametrize("state", REOPENED_STATES)
    def test_reading_twice_lists_the_same(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        quarantine_and_reopen(receipt_store, OTHER_KEY_VERSION)
        state(receipt_store, clock, VERSION)

        first_reading = reopened_versions(receipt_store)

        assert reopened_versions(receipt_store) == first_reading

    @pytest.mark.parametrize("state", REOPENED_STATES)
    def test_reading_leaves_the_receipts_of_the_object_unchanged(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        before = receipts_of_object(receipt_store)

        reopened_versions(receipt_store)

        assert receipts_of_object(receipt_store) == before

    def test_reading_leaves_a_reopened_generation_claimable(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)
        reopened_versions(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.pending == ()

    def test_reading_leaves_a_held_generation_held(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)
        acquired_claim(receipt_store)
        reopened_versions(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    def test_reading_keeps_the_staged_envelopes_waiting_for_the_next_claim(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine_and_reopen(receipt_store)
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        let_lease_expire(clock)
        reopened_versions(receipt_store)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES

    def test_reading_does_not_reopen_a_quarantined_generation(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine(receipt_store)
        reopened_versions(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        quarantined = listed_versions(
            receipt_store, INVENTORY, ReceiptStatus.QUARANTINED
        )
        assert claim.status is ClaimStatus.FINALIZED
        assert quarantined == [VERSION]

    @pytest.mark.parametrize("status", STATUSES_OTHER_THAN_QUARANTINED)
    def test_a_reopened_generation_completed_in_another_final_status_cannot_be_reopened_again(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        quarantine_and_reopen(receipt_store)
        complete_for_table(receipt_store, VERSION, status)

        reopened_again = receipt_store.reopen(VERSION)

        assert reopened_again is False
        assert reopened_versions(receipt_store) == ()
        assert listed_versions(receipt_store, INVENTORY, status) == [VERSION]
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_the_new_holder_completes_a_reopened_generation_after_the_first_holder_was_refused(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine_and_reopen(receipt_store)
        first_holder, second_holder = take_over(receipt_store, clock)
        fenced_by(complete_as_committed, receipt_store, first_holder)
        listed_after_refusal = reopened_versions(receipt_store)

        receipt_store.complete(
            second_holder, Receipt(VERSION, ReceiptStatus.COMMITTED, table=INVENTORY)
        )

        assert token_of(first_holder) != token_of(second_holder)
        assert listed_after_refusal == (VERSION,)
        assert reopened_versions(receipt_store) == ()
        committed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)
        assert committed == [VERSION]

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_a_receipt_refused_for_another_version_leaves_a_reopened_generation_listed(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        quarantine_and_reopen(receipt_store)
        holder = acquired_claim(receipt_store)

        fenced_by(complete_with_receipt_for(other), receipt_store, holder)

        assert exact_forms(reopened_versions(receipt_store)) == exact_forms([VERSION])

    @pytest.mark.parametrize("other", INDEPENDENT_VERSIONS)
    def test_an_intended_receipt_refused_for_another_version_leaves_a_reopened_generation_listed(
        self, receipt_store: ReceiptStore, other: ObjectVersion
    ) -> None:
        quarantine_and_reopen(receipt_store)
        holder = acquired_claim(receipt_store)

        fenced_by(stage_intended_receipt_for(other), receipt_store, holder)

        assert exact_forms(reopened_versions(receipt_store)) == exact_forms([VERSION])

    def test_envelopes_too_large_for_the_store_leave_a_reopened_generation_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)
        holder = acquired_claim(receipt_store)

        self.refused_staging(receipt_store, holder)

        assert reopened_versions(receipt_store) == (VERSION,)

    def test_a_refused_reopen_of_a_reopened_generation_keeps_its_staged_envelopes(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine_and_reopen(receipt_store)
        receipt_store.stage(acquired_claim(receipt_store), STAGED_ENVELOPES)
        let_lease_expire(clock)

        receipt_store.reopen(VERSION)

        claim = acquired_claim(receipt_store)
        assert claim.pending == STAGED_ENVELOPES
        assert reopened_versions(receipt_store) == (VERSION,)

    def test_a_generation_quarantined_again_without_a_table_is_reopened_for_no_table(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store)
        complete_for_table(receipt_store, VERSION, ReceiptStatus.QUARANTINED, None)

        receipt_store.reopen(VERSION)

        listed = [reopened_versions(receipt_store, table) for table in EVERY_TABLE]
        assert listed == [(), (), ()]

    def test_generations_of_one_object_reopened_for_different_tables_are_listed_for_their_own_table(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store, VERSION, INVENTORY)
        quarantine_and_reopen(receipt_store, REWRITTEN_VERSION, RATES)

        assert reopened_versions(receipt_store, INVENTORY) == (VERSION,)
        assert reopened_versions(receipt_store, RATES) == (REWRITTEN_VERSION,)

    @pytest.mark.parametrize("state", REOPENED_STATES)
    def test_a_reopened_generation_is_listed_under_no_final_status(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        assert listed_in_every_final_status(receipt_store) == []

    def test_a_reopened_generation_stays_listed_however_long_nobody_claims_it(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine_and_reopen(receipt_store)

        clock.advance(ONE_MONTH)

        assert reopened_versions(receipt_store) == (VERSION,)

    @pytest.mark.parametrize("given", GIVEN_WRITE_ORDINALS)
    def test_the_store_replaces_a_write_ordinal_given_by_the_caller_with_the_stored_one(
        self, receipt_store: ReceiptStore, given: int
    ) -> None:
        completed = replace(rewritable_receipt(), write_ordinal=given)
        receipt_store.complete(acquired_claim(receipt_store), completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(completed, completed_at=START, write_ordinal=0)
        assert listed == [stamped]
        assert receipts_of_object(receipt_store) == ObjectReceipts(final=(stamped,))

    @pytest.mark.parametrize("given", GIVEN_WRITE_ORDINALS)
    def test_the_store_stamps_the_stored_write_ordinal_on_a_receipt_completed_after_a_rewrite(
        self, receipt_store: ReceiptStore, given: int
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        completed = replace(receipt_after_rewrite(), write_ordinal=given)
        receipt_store.complete(holder, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(completed, completed_at=START, write_ordinal=1)
        assert listed == [stamped]
        assert receipts_of_object(receipt_store) == ObjectReceipts(final=(stamped,))

    @pytest.mark.parametrize(
        ("first", "evidence", "completed", "expected"), COMPLETIONS_AFTER_A_REWRITE
    )
    def test_a_receipt_completed_after_a_rewrite_is_recorded_with_the_evidence_of_the_newest_write_seen(
        self,
        receipt_store: ReceiptStore,
        first: EvidencePair,
        evidence: WriteEvidence,
        completed: EvidencePair,
        expected: EvidencePair,
    ) -> None:
        complete_before_and_after_a_rewrite(receipt_store, first, evidence, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(
            receipt_with_evidence(*expected), completed_at=START, write_ordinal=1
        )
        assert listed == [stamped]
        assert receipts_of_object(receipt_store) == ObjectReceipts(final=(stamped,))
        assert receipt_store.claim(VERSION, LEASE) == Claim.finalized(
            VERSION, final_receipt=stamped
        )

    @pytest.mark.parametrize("receipt", LISTED_RECEIPTS)
    def test_a_finalized_claim_carries_the_receipt_the_generation_was_completed_with(
        self, receipt_store: ReceiptStore, receipt: Receipt
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim == Claim.finalized(
            VERSION, final_receipt=replace(receipt, completed_at=START)
        )

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    @pytest.mark.parametrize("partition", RECEIPTS_WITHOUT_A_TABLE)
    def test_a_finalized_claim_carries_a_receipt_completed_without_a_table(
        self,
        receipt_store: ReceiptStore,
        status: ReceiptStatus,
        partition: PartitionRef | None,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store), Receipt(VERSION, status, partition)
        )

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim == Claim.finalized(
            VERSION,
            final_receipt=Receipt(VERSION, status, partition, completed_at=START),
        )

    @pytest.mark.parametrize("given", COMPLETION_TIMES_GIVEN_BY_CALLERS)
    def test_a_finalized_claim_carries_the_completion_time_of_the_store_clock(
        self, receipt_store: ReceiptStore, clock: ManualClock, given: datetime
    ) -> None:
        clock.advance(ONE_MINUTE)
        completed = Receipt(
            VERSION, ReceiptStatus.COMMITTED, table=INVENTORY, completed_at=given
        )
        receipt_store.complete(acquired_claim(receipt_store), completed)

        claim = receipt_store.claim(VERSION, LEASE)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)
        assert final_receipt_of(claim) == completed_receipt(
            VERSION, at=START + ONE_MINUTE
        )
        assert [final_receipt_of(claim)] == listed

    @pytest.mark.parametrize(("held", "completed"), SAME_OBJECT_VERSIONS)
    def test_a_finalized_claim_carries_the_version_the_generation_was_completed_with(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held),
            Receipt(completed, ReceiptStatus.COMMITTED, table=INVENTORY),
        )

        claim = receipt_store.claim(held, LEASE)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)
        assert [final_receipt_of(claim)] == listed
        assert exact_forms([final_receipt_of(claim).version]) == exact_forms(
            receipt.version for receipt in listed
        )

    def test_a_finalized_claim_of_a_generation_completed_again_carries_the_latest_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        quarantine_and_reopen(receipt_store)
        clock.advance(ONE_MINUTE)
        complete_for_table(receipt_store, VERSION, ReceiptStatus.COMMITTED)

        claim = receipt_store.claim(VERSION, LEASE)

        assert final_receipt_of(claim) == completed_receipt(
            VERSION, at=START + ONE_MINUTE
        )

    @pytest.mark.parametrize("state", CLAIMABLE_STATES)
    def test_a_claimable_generation_that_was_never_rewritten_is_claimed_with_write_ordinal_0(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.write_ordinal == 0

    @pytest.mark.parametrize("state", CLAIMABLE_REWRITTEN_STATES)
    def test_a_rewritten_generation_is_claimed_with_the_stored_write_ordinal_whatever_happens_to_its_lease(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.write_ordinal == 1

    def test_a_busy_claim_of_a_rewritten_generation_carries_no_write_ordinal(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        claim_after_rewrite(receipt_store)

        busy = receipt_store.claim(VERSION, LEASE)

        assert busy == Claim.busy(VERSION)

    @pytest.mark.parametrize(("receipt", "evidence"), REWRITES)
    def test_a_rewrite_of_a_final_generation_reports_true(
        self, receipt_store: ReceiptStore, receipt: Receipt, evidence: WriteEvidence
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        rewritten = receipt_store.reopen_rewritten(VERSION, evidence)

        assert rewritten is True

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_rewrite_of_a_generation_in_any_final_status_reports_true(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_rewritable(receipt_store, status=status)

        rewritten = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten is True

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    @pytest.mark.parametrize("partition", RECEIPTS_WITHOUT_A_TABLE)
    def test_a_rewrite_of_a_receipt_completed_without_a_table_reports_true(
        self,
        receipt_store: ReceiptStore,
        status: ReceiptStatus,
        partition: PartitionRef | None,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store),
            Receipt(
                VERSION,
                status,
                partition,
                sequencer=STORED_SEQUENCER,
                last_modified=STORED_LAST_MODIFIED,
            ),
        )

        rewritten = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten is True
        assert receipts_of_object(receipt_store).final == ()

    @pytest.mark.parametrize("evidence", NEWER_EVIDENCE_SHAPES)
    def test_a_rewritten_generation_can_be_claimed_again(
        self, receipt_store: ReceiptStore, evidence: WriteEvidence
    ) -> None:
        complete_rewritable(receipt_store)
        receipt_store.reopen_rewritten(VERSION, evidence)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.version == VERSION
        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_a_rewritten_generation_is_claimed_with_the_next_write_ordinal(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim == Claim.acquired(VERSION, token_of(claim), write_ordinal=1)

    @pytest.mark.parametrize("evidence", NEWER_EVIDENCE_SHAPES)
    @pytest.mark.parametrize("version", REWRITABLE_VERSIONS)
    def test_a_rewritten_generation_is_reported_in_flight_with_the_evidence_of_the_rewrite(
        self,
        receipt_store: ReceiptStore,
        version: ObjectVersion,
        evidence: WriteEvidence,
    ) -> None:
        complete_rewritable(receipt_store, version)
        rewrite(receipt_store, version, evidence)

        reported = receipts_of_object(receipt_store, version.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms(
            [version_rewritten_by(version, evidence)]
        )

    @pytest.mark.parametrize(("held", "completed"), REWRITABLE_SAME_GENERATIONS)
    def test_a_rewritten_generation_is_reported_with_the_version_of_its_claim(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held), rewritable_receipt(completed)
        )
        rewrite(receipt_store, held)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms(
            [version_rewritten_by(held, NEWER_EVIDENCE)]
        )

    @pytest.mark.parametrize(("held", "completed"), REWRITABLE_SAME_GENERATIONS)
    def test_a_generation_rewritten_with_the_completed_version_is_reported_with_the_version_of_its_claim(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        completed: ObjectVersion,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store, held), rewritable_receipt(completed)
        )
        rewrite(receipt_store, completed)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms(
            [version_rewritten_by(held, NEWER_EVIDENCE)]
        )

    @pytest.mark.parametrize(("held", "claimed"), REWRITABLE_SAME_GENERATIONS)
    def test_the_next_acquired_claim_replaces_the_evidence_of_the_rewrite_with_its_own_version(
        self,
        receipt_store: ReceiptStore,
        held: ObjectVersion,
        claimed: ObjectVersion,
    ) -> None:
        complete_rewritable(receipt_store, held)
        rewrite(receipt_store, held)
        acquired_claim(receipt_store, claimed)

        reported = receipts_of_object(receipt_store, held.key)

        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms([claimed])

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_rewritten_generation_leaves_the_final_listing_of_its_table(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_rewritable(receipt_store, status=status)
        rewrite(receipt_store)

        assert listed_receipts(receipt_store, INVENTORY, status) == []
        assert listed_in_every_final_status(receipt_store) == []

    @pytest.mark.parametrize("state", REWRITTEN_STATES)
    def test_a_rewritten_generation_is_listed_under_no_final_status(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        assert listed_in_every_final_status(receipt_store) == []

    @pytest.mark.parametrize("state", REWRITTEN_STATES)
    def test_a_rewritten_generation_is_never_listed_as_reopened(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        listed = [reopened_versions(receipt_store, table) for table in EVERY_TABLE]
        assert listed == [(), (), ()]

    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_generation_rewritten_from_any_final_status_is_never_listed_as_reopened(
        self, receipt_store: ReceiptStore, status: ReceiptStatus
    ) -> None:
        complete_rewritable(receipt_store, status=status)
        rewrite(receipt_store)

        listed = [reopened_versions(receipt_store, table) for table in EVERY_TABLE]
        assert listed == [(), (), ()]

    def test_a_rewrite_leaves_a_quarantine_reopened_generation_listed(
        self, receipt_store: ReceiptStore
    ) -> None:
        quarantine_and_reopen(receipt_store, OTHER_KEY_VERSION)
        complete_rewritable(receipt_store)
        rewrite(receipt_store)

        assert reopened_versions(receipt_store) == (OTHER_KEY_VERSION,)

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_the_claim_that_completed_a_generation_is_fenced_as_soon_as_it_is_rewritten(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        spent = acquired_claim(receipt_store)
        receipt_store.complete(spent, rewritable_receipt())
        rewrite(receipt_store)

        fenced = fenced_by(operation, receipt_store, spent)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_the_claim_that_completed_a_generation_stays_fenced_after_a_rewrite(
        self, receipt_store: ReceiptStore, operation: ClaimOperation
    ) -> None:
        spent = acquired_claim(receipt_store)
        receipt_store.complete(spent, rewritable_receipt())
        claim_after_rewrite(receipt_store)

        fenced = fenced_by(operation, receipt_store, spent)

        assert fenced.version == VERSION

    def test_a_rewritten_generation_can_be_completed_again(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        clock.advance(ONE_MINUTE)
        completed = receipt_after_rewrite(ReceiptStatus.REMOVED)
        receipt_store.complete(holder, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.REMOVED)

        stamped = replace(completed, completed_at=START + ONE_MINUTE, write_ordinal=1)
        assert listed == [stamped]
        assert listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED) == []
        assert receipts_of_object(receipt_store) == ObjectReceipts(final=(stamped,))
        assert receipt_store.claim(VERSION, LEASE) == Claim.finalized(
            VERSION, final_receipt=stamped
        )

    def test_a_rewrite_leaves_other_generations_and_keys_final(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store, VERSION)
        complete_rewritable(receipt_store, REWRITTEN_VERSION)
        complete_rewritable(receipt_store, OTHER_KEY_VERSION)
        rewrite(receipt_store, VERSION)

        listed = listed_versions(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert in_listing_order(listed) == in_listing_order(
            [REWRITTEN_VERSION, OTHER_KEY_VERSION]
        )
        assert receipt_store.claim(REWRITTEN_VERSION, LEASE).status is (
            ClaimStatus.FINALIZED
        )
        assert receipt_store.claim(OTHER_KEY_VERSION, LEASE).status is (
            ClaimStatus.FINALIZED
        )

    def test_reading_leaves_a_rewritten_generation_claimable_with_the_next_write_ordinal(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)
        receipts_of_object(receipt_store)
        reopened_versions(receipt_store)
        listed_in_every_final_status(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.write_ordinal == 1

    @pytest.mark.parametrize(("receipt", "evidence"), NOT_REWRITES)
    def test_evidence_that_is_not_newer_reports_false(
        self, receipt_store: ReceiptStore, receipt: Receipt, evidence: WriteEvidence
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)

        rewritten = receipt_store.reopen_rewritten(VERSION, evidence)

        assert rewritten is False

    @pytest.mark.parametrize(("receipt", "evidence"), NOT_REWRITES)
    def test_evidence_that_is_not_newer_leaves_the_generation_final(
        self, receipt_store: ReceiptStore, receipt: Receipt, evidence: WriteEvidence
    ) -> None:
        receipt_store.complete(acquired_claim(receipt_store), receipt)
        receipt_store.reopen_rewritten(VERSION, evidence)

        claim = receipt_store.claim(VERSION, LEASE)

        stamped = replace(receipt, completed_at=START)
        assert claim == Claim.finalized(VERSION, final_receipt=stamped)
        assert receipts_of_object(receipt_store) == ObjectReceipts(final=(stamped,))
        assert listed_receipts(receipt_store, INVENTORY, receipt.status) == [stamped]

    def test_a_rewrite_of_an_unknown_generation_reports_false(
        self, receipt_store: ReceiptStore
    ) -> None:
        rewritten = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten is False

    def test_a_rewrite_of_an_unknown_generation_records_nothing(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert receipts_of_object(receipt_store) == ObjectReceipts()
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 0

    def test_a_rewrite_of_another_generation_of_the_object_reports_false(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store, VERSION)

        rewritten = receipt_store.reopen_rewritten(REWRITTEN_VERSION, NEWER_EVIDENCE)

        assert rewritten is False
        assert receipts_of_object(receipt_store).in_flight == ()
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_a_rewrite_of_another_key_reports_false(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store, VERSION)

        rewritten = receipt_store.reopen_rewritten(OTHER_KEY_VERSION, NEWER_EVIDENCE)

        assert rewritten is False
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED
        assert receipts_of_object(receipt_store, OTHER_KEY) == ObjectReceipts()

    @pytest.mark.parametrize("state", ANY_IN_FLIGHT_STATES)
    def test_a_rewrite_of_a_generation_in_flight_reports_false(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)

        rewritten = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        assert rewritten is False

    @pytest.mark.parametrize("state", ANY_IN_FLIGHT_STATES)
    def test_a_rewrite_of_a_generation_in_flight_leaves_it_in_flight(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        before = receipts_of_object(receipt_store)

        receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        reported = receipts_of_object(receipt_store)
        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms(before.in_flight)

    @pytest.mark.parametrize("state", HELD_BY_ANY_WRITE_STATES)
    def test_a_rewrite_of_a_held_generation_keeps_the_lease(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("state", CLAIMABLE_REWRITTEN_STATES)
    def test_a_second_rewrite_before_the_generation_is_completed_keeps_the_write_ordinal(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.write_ordinal == 1

    @pytest.mark.parametrize("state", STAGED_CLAIMABLE_STATES)
    def test_a_refused_rewrite_keeps_the_staged_envelopes(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES
        assert claim.write_ordinal == 0

    @pytest.mark.parametrize("state", INTENT_STAGED_CLAIMABLE_STATES)
    def test_a_refused_rewrite_keeps_the_intended_receipt(
        self, receipt_store: ReceiptStore, clock: ManualClock, state: InFlightState
    ) -> None:
        state(receipt_store, clock, VERSION)
        receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        claim = acquired_claim(receipt_store)

        assert claim.pending == STAGED_ENVELOPES
        assert claim.intended_receipt == intended_receipt_for(VERSION)
        assert claim.write_ordinal == 0

    @pytest.mark.parametrize("version", VERSION_ID_GENERATIONS)
    def test_a_rewrite_of_a_versioned_generation_reports_false(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        complete_rewritable(receipt_store, version)

        rewritten = receipt_store.reopen_rewritten(version, NEWER_EVIDENCE)

        assert rewritten is False

    @pytest.mark.parametrize("version", VERSION_ID_GENERATIONS)
    def test_a_rewrite_of_a_versioned_generation_leaves_it_final(
        self, receipt_store: ReceiptStore, version: ObjectVersion
    ) -> None:
        complete_rewritable(receipt_store, version)
        receipt_store.reopen_rewritten(version, NEWER_EVIDENCE)

        claim = receipt_store.claim(version, LEASE)

        stamped = replace(rewritable_receipt(version), completed_at=START)
        assert claim == Claim.finalized(version, final_receipt=stamped)
        assert receipts_of_object(receipt_store, version.key) == ObjectReceipts(
            final=(stamped,)
        )

    def test_a_rewrite_reports_true_only_once(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)

        first = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)
        second = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert [first, second] == [True, False]
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 1

    def test_rewrites_chain_with_a_growing_write_ordinal(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        first = claim_after_rewrite(receipt_store)
        receipt_store.complete(first, receipt_after_rewrite())
        second = claim_after_rewrite(receipt_store, evidence=NEWEST_EVIDENCE)
        completed = receipt_after_rewrite(evidence=NEWEST_EVIDENCE)
        receipt_store.complete(second, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [first.write_ordinal, second.write_ordinal] == [1, 2]
        assert listed == [replace(completed, completed_at=START, write_ordinal=2)]

    def test_evidence_that_was_newer_than_the_first_receipt_is_not_newer_than_the_receipt_completed_after_the_rewrite(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        receipt_store.complete(holder, receipt_after_rewrite())

        rewritten_again = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten_again is False
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_a_receipt_completed_after_a_rewrite_without_evidence_can_be_rewritten_by_evidence_newer_than_the_rewrite(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        receipt_store.complete(holder, receipt_with_evidence())

        rewritten_again = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        assert rewritten_again is True
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 2

    def test_a_receipt_completed_after_a_rewrite_without_evidence_cannot_be_rewritten_by_the_evidence_of_the_rewrite(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        receipt_store.complete(holder, receipt_with_evidence())

        rewritten_again = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten_again is False
        assert receipt_store.claim(VERSION, LEASE).status is ClaimStatus.FINALIZED

    def test_a_quarantine_reopen_keeps_the_write_ordinal(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        receipt_store.complete(holder, receipt_after_rewrite(ReceiptStatus.QUARANTINED))
        receipt_store.reopen(VERSION)
        reopened = acquired_claim(receipt_store)
        completed = receipt_after_rewrite()
        receipt_store.complete(reopened, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert reopened.write_ordinal == 1
        assert listed == [replace(completed, completed_at=START, write_ordinal=1)]

    @pytest.mark.parametrize("stage", STAGING_BEFORE_COMPLETION)
    def test_staged_work_from_before_the_final_receipt_does_not_come_back_after_a_rewrite(
        self, receipt_store: ReceiptStore, stage: ClaimOperation
    ) -> None:
        holder = acquired_claim(receipt_store)
        stage(receipt_store, holder)
        receipt_store.complete(holder, rewritable_receipt())
        rewrite(receipt_store)

        claim = receipt_store.claim(VERSION, LEASE)

        assert claim.pending == ()
        assert claim.intended_receipt is None

    def test_a_generation_completed_by_a_holder_whose_lease_expired_unclaimed_can_be_rewritten(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        holder = acquired_claim(receipt_store)
        let_lease_expire(clock)
        receipt_store.complete(holder, rewritable_receipt())

        rewritten = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert rewritten is True
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 1

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_holder_that_lost_its_lease_is_fenced_once_the_generation_that_took_over_is_rewritten(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        lost, taker = take_over(receipt_store, clock)
        receipt_store.complete(taker, rewritable_receipt())
        rewrite(receipt_store)

        fenced = fenced_by(operation, receipt_store, lost)

        assert fenced.version == VERSION

    @pytest.mark.parametrize("operation", CLAIM_OPERATIONS)
    def test_a_holder_that_lost_its_lease_stays_fenced_while_the_rewritten_generation_is_held_again(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        operation: ClaimOperation,
    ) -> None:
        lost, taker = take_over(receipt_store, clock)
        receipt_store.complete(taker, rewritable_receipt())
        holder = claim_after_rewrite(receipt_store)
        fenced_by(operation, receipt_store, lost)
        completed = receipt_after_rewrite()
        receipt_store.complete(holder, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(completed, completed_at=clock.now(), write_ordinal=1)
        assert listed == [stamped]

    def test_a_holder_that_took_over_a_rewritten_generation_completes_it_with_the_same_write_ordinal(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)
        lost, taker = take_over(receipt_store, clock)
        completed = receipt_after_rewrite()
        receipt_store.complete(taker, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(completed, completed_at=clock.now(), write_ordinal=1)
        assert [lost.write_ordinal, taker.write_ordinal] == [1, 1]
        assert listed == [stamped]
        assert fenced_by(complete_as_committed, receipt_store, lost).version == VERSION

    def test_a_generation_rewritten_after_a_quarantine_reopen_and_a_completion_gets_the_next_write_ordinal(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store, status=ReceiptStatus.QUARANTINED)
        assert receipt_store.reopen(VERSION) is True
        reopened = acquired_claim(receipt_store)
        receipt_store.complete(reopened, rewritable_receipt())
        rewritten = claim_after_rewrite(receipt_store)
        completed = receipt_after_rewrite()
        receipt_store.complete(rewritten, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [reopened.write_ordinal, rewritten.write_ordinal] == [0, 1]
        assert listed == [replace(completed, completed_at=START, write_ordinal=1)]
        assert reopened_versions(receipt_store) == ()

    def test_a_generation_rewritten_on_either_side_of_a_quarantine_reopen_gets_the_write_ordinal_of_each_rewrite(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        first = claim_after_rewrite(receipt_store)
        receipt_store.complete(first, receipt_after_rewrite(ReceiptStatus.QUARANTINED))
        assert receipt_store.reopen(VERSION) is True
        reopened = acquired_claim(receipt_store)
        receipt_store.complete(reopened, receipt_after_rewrite())
        second = claim_after_rewrite(receipt_store, evidence=NEWEST_EVIDENCE)
        completed = receipt_after_rewrite(evidence=NEWEST_EVIDENCE)
        receipt_store.complete(second, completed)

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        ordinals = [first.write_ordinal, reopened.write_ordinal, second.write_ordinal]
        assert ordinals == [1, 1, 2]
        assert listed == [replace(completed, completed_at=START, write_ordinal=2)]

    def test_a_generation_quarantined_after_a_rewrite_is_listed_as_reopened_once_reopened(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        complete_after_rewrite(receipt_store, status=ReceiptStatus.QUARANTINED)
        listed_before = reopened_versions(receipt_store)

        reopened = receipt_store.reopen(VERSION)

        assert listed_before == ()
        assert reopened is True
        assert reopened_versions(receipt_store) == (VERSION,)
        assert (
            listed_receipts(receipt_store, INVENTORY, ReceiptStatus.QUARANTINED) == []
        )

    @pytest.mark.parametrize(
        ("first", "evidence", "completed", "later"), REWRITES_AFTER_A_REWRITE
    )
    def test_evidence_newer_than_the_newest_write_seen_rewrites_again(
        self,
        receipt_store: ReceiptStore,
        first: EvidencePair,
        evidence: WriteEvidence,
        completed: EvidencePair,
        later: WriteEvidence,
    ) -> None:
        complete_before_and_after_a_rewrite(receipt_store, first, evidence, completed)

        rewritten_again = receipt_store.reopen_rewritten(VERSION, later)

        reported = receipts_of_object(receipt_store)
        assert rewritten_again is True
        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms(
            [version_rewritten_by(VERSION, later)]
        )
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 2

    @pytest.mark.parametrize(
        ("first", "evidence", "completed", "later"), NOT_REWRITES_AFTER_A_REWRITE
    )
    def test_evidence_that_does_not_describe_a_newer_write_than_the_newest_seen_leaves_the_generation_final(
        self,
        receipt_store: ReceiptStore,
        first: EvidencePair,
        evidence: WriteEvidence,
        completed: EvidencePair,
        later: WriteEvidence,
    ) -> None:
        complete_before_and_after_a_rewrite(receipt_store, first, evidence, completed)

        rewritten_again = receipt_store.reopen_rewritten(VERSION, later)

        claim = receipt_store.claim(VERSION, LEASE)
        assert rewritten_again is False
        assert claim.status is ClaimStatus.FINALIZED
        assert final_receipt_of(claim).write_ordinal == 1
        assert receipts_of_object(receipt_store) == ObjectReceipts(
            final=(final_receipt_of(claim),)
        )

    @pytest.mark.parametrize(
        ("stored", "evidence_sequencer", "rewritten"), SEQUENCER_WIDTHS
    )
    def test_sequencers_are_compared_as_numbers_whatever_their_width_or_case(
        self,
        receipt_store: ReceiptStore,
        stored: Sequencer,
        evidence_sequencer: Sequencer,
        rewritten: bool,
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store), receipt_with_evidence(stored)
        )

        result = receipt_store.reopen_rewritten(
            VERSION, WriteEvidence(evidence_sequencer)
        )

        assert result is rewritten

    @pytest.mark.parametrize(("last_modified", "rewritten"), LAST_MODIFIED_INSTANTS)
    def test_last_modified_is_compared_to_the_microsecond_whatever_its_zone(
        self, receipt_store: ReceiptStore, last_modified: datetime, rewritten: bool
    ) -> None:
        stored = receipt_with_evidence(
            last_modified=FRACTIONAL_LAST_MODIFIED.astimezone(NEW_YORK)
        )
        receipt_store.complete(acquired_claim(receipt_store), stored)

        result = receipt_store.reopen_rewritten(
            VERSION, WriteEvidence(last_modified=last_modified)
        )

        assert result is rewritten

    def test_a_rewritten_generation_is_reported_with_the_last_modified_of_the_rewrite_to_the_microsecond(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        evidence = WriteEvidence(
            last_modified=(FRACTIONAL_LAST_MODIFIED + ONE_HOUR).astimezone(NEW_YORK)
        )
        rewrite(receipt_store, VERSION, evidence)

        reported = receipts_of_object(receipt_store)

        assert exact_forms(reported.in_flight) == exact_forms(
            [version_rewritten_by(VERSION, evidence)]
        )

    def test_each_rewritten_generation_of_an_object_is_reported_with_its_own_evidence(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store, VERSION)
        complete_rewritable(receipt_store, REWRITTEN_VERSION)
        rewrite(receipt_store, VERSION, NEWER_EVIDENCE)
        rewrite(receipt_store, REWRITTEN_VERSION, NEWEST_EVIDENCE)

        reported = receipts_of_object(receipt_store)

        expected = in_listing_order(
            [
                version_rewritten_by(VERSION, NEWER_EVIDENCE),
                version_rewritten_by(REWRITTEN_VERSION, NEWEST_EVIDENCE),
            ]
        )
        assert reported.final == ()
        assert exact_forms(reported.in_flight) == exact_forms(expected)

    def test_write_ordinals_count_the_rewrites_of_each_generation_apart(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store, VERSION)
        complete_rewritable(receipt_store, REWRITTEN_VERSION)
        complete_rewritable(receipt_store, OTHER_KEY_VERSION)
        complete_after_rewrite(receipt_store, VERSION)

        twice = claim_after_rewrite(receipt_store, VERSION, NEWEST_EVIDENCE)
        once = claim_after_rewrite(receipt_store, REWRITTEN_VERSION)
        other_key = claim_after_rewrite(receipt_store, OTHER_KEY_VERSION)

        ordinals = [twice.write_ordinal, once.write_ordinal, other_key.write_ordinal]
        assert ordinals == [2, 1, 1]

    @pytest.mark.parametrize(("history", "write_ordinal"), FINAL_HISTORIES)
    def test_the_finalized_claim_carries_the_receipt_the_object_reports(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        history: InFlightState,
        write_ordinal: int,
    ) -> None:
        history(receipt_store, clock, VERSION)

        claim = receipt_store.claim(VERSION, LEASE)

        final = final_receipt_of(claim)
        reported = receipts_of_object(receipt_store).final
        assert reported == (final,)
        assert final.write_ordinal == write_ordinal
        assert exact_forms([final.version]) == exact_forms(
            receipt.version for receipt in reported
        )
        assert listed_receipts(receipt_store, INVENTORY, final.status) == [final]

    def test_every_generation_of_an_object_agrees_between_its_finalized_claim_and_the_object_report(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        versions = [VERSION, REWRITTEN_VERSION, generation_numbered(3)]
        leave_completed_after_two_rewrites(receipt_store, clock, versions[0])
        leave_completed_once(receipt_store, clock, versions[1])
        leave_completed_after_a_quarantine_reopen(receipt_store, clock, versions[2])

        claimed = {
            version.generation: final_receipt_of(receipt_store.claim(version, LEASE))
            for version in versions
        }

        reported = {
            receipt.version.generation: receipt
            for receipt in receipts_of_object(receipt_store).final
        }
        assert claimed == reported
        assert sorted(receipt.write_ordinal for receipt in reported.values()) == [
            0,
            0,
            2,
        ]

    @pytest.mark.parametrize("evidence", NEWER_EVIDENCE_SHAPES)
    def test_a_stale_redelivery_completed_after_a_rewrite_does_not_let_the_same_evidence_rewrite_again(
        self, receipt_store: ReceiptStore, evidence: WriteEvidence
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store, VERSION, evidence)
        complete_as_a_stale_redelivery(receipt_store, SEQUENCED_VERSION)

        replayed = receipt_store.reopen_rewritten(VERSION, evidence)

        claim = receipt_store.claim(VERSION, LEASE)
        assert replayed is False
        assert claim.status is ClaimStatus.FINALIZED
        assert final_receipt_of(claim).write_ordinal == 1
        assert receipts_of_object(receipt_store).in_flight == ()

    def test_evidence_newer_than_a_stale_redelivery_completed_after_a_rewrite_rewrites_again(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)
        complete_as_a_stale_redelivery(receipt_store)

        rewritten_again = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        assert rewritten_again is True
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 2

    def test_a_stale_redelivery_is_still_given_the_rewritten_generation_to_claim(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)

        claim = receipt_store.claim(SEQUENCED_VERSION, LEASE)

        reported = receipts_of_object(receipt_store)
        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.write_ordinal == 1
        assert exact_forms(reported.in_flight) == exact_forms([SEQUENCED_VERSION])

    def test_a_holder_that_took_over_a_rewritten_generation_is_recorded_with_the_evidence_of_the_rewrite(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)
        _, taker = take_over(receipt_store, clock)
        receipt_store.complete(taker, rewritable_receipt())

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(
            receipt_with_evidence(*NEWER_PAIR),
            completed_at=clock.now(),
            write_ordinal=1,
        )
        assert listed == [stamped]

    def test_the_evidence_of_the_newest_write_is_kept_across_rewrites_without_blending_earlier_writes(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store),
            receipt_with_evidence(STORED_SEQUENCER, NEWEST_LAST_MODIFIED),
        )
        first = claim_after_rewrite(receipt_store, VERSION, NEWER_EVIDENCE)
        receipt_store.complete(first, receipt_with_evidence())
        second = claim_after_rewrite(
            receipt_store, VERSION, WriteEvidence(NEWEST_SEQUENCER)
        )
        receipt_store.complete(
            second, receipt_with_evidence(last_modified=OLDER_LAST_MODIFIED)
        )

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert [first.write_ordinal, second.write_ordinal] == [1, 2]
        assert evidence_of(final) == (NEWEST_SEQUENCER, None)
        assert receipts_of_object(receipt_store).final == (final,)
        assert listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED) == [
            final
        ]

    def test_the_newest_evidence_is_kept_for_each_generation_apart(
        self, receipt_store: ReceiptStore
    ) -> None:
        versions = [VERSION, REWRITTEN_VERSION, OTHER_KEY_VERSION]
        for version in versions:
            complete_rewritable(receipt_store, version)
        rewrite(receipt_store, VERSION, NEWEST_EVIDENCE)
        rewrite(receipt_store, REWRITTEN_VERSION, NEWER_EVIDENCE)
        rewrite(receipt_store, OTHER_KEY_VERSION, NEWER_EVIDENCE)
        for version in versions:
            receipt_store.complete(
                acquired_claim(receipt_store, version),
                receipt_with_evidence(version=version),
            )

        kept = [
            evidence_of(final_receipt_of(receipt_store.claim(version, LEASE)))
            for version in versions
        ]

        assert kept == [NEWEST_PAIR, NEWER_PAIR, NEWER_PAIR]

    def test_evidence_refused_for_a_generation_in_flight_is_not_remembered(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        refused = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)
        receipt_store.complete(holder, rewritable_receipt())

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert refused is False
        assert evidence_of(final) == STORED_PAIR
        assert receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE) is True

    def test_evidence_refused_for_a_final_generation_is_not_remembered(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        refused = receipt_store.reopen_rewritten(
            VERSION, WriteEvidence(STORED_SEQUENCER, NEWEST_LAST_MODIFIED)
        )
        rewrite(receipt_store)
        receipt_store.complete(acquired_claim(receipt_store), receipt_with_evidence())

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert refused is False
        assert evidence_of(final) == NEWER_PAIR

    @pytest.mark.parametrize(
        ("completed", "expected"), COMPLETIONS_AFTER_A_QUARANTINE_REOPEN
    )
    def test_a_receipt_completed_after_a_quarantine_reopen_is_recorded_with_the_evidence_of_the_newest_write_seen(
        self,
        receipt_store: ReceiptStore,
        completed: EvidencePair,
        expected: EvidencePair,
    ) -> None:
        complete_rewritable(receipt_store, status=ReceiptStatus.QUARANTINED)
        assert receipt_store.reopen(VERSION) is True
        receipt_store.complete(
            acquired_claim(receipt_store), receipt_with_evidence(*completed)
        )

        listed = listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        stamped = replace(
            receipt_with_evidence(*expected), completed_at=START, write_ordinal=0
        )
        assert listed == [stamped]
        assert receipts_of_object(receipt_store) == ObjectReceipts(final=(stamped,))
        assert receipt_store.claim(VERSION, LEASE) == Claim.finalized(
            VERSION, final_receipt=stamped
        )

    def test_a_stale_redelivery_completed_after_a_quarantine_reopen_does_not_let_older_evidence_rewrite(
        self, receipt_store: ReceiptStore
    ) -> None:
        receipt_store.complete(
            acquired_claim(receipt_store),
            receipt_with_evidence(*NEWER_PAIR, status=ReceiptStatus.QUARANTINED),
        )
        assert receipt_store.reopen(VERSION) is True
        complete_as_a_stale_redelivery(receipt_store)

        stale_rewrite = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)
        newer_rewrite = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        assert [stale_rewrite, newer_rewrite] == [False, True]
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 1

    @pytest.mark.parametrize("quarantined", EVIDENCE_QUARANTINED_AFTER_A_REWRITE)
    def test_a_stale_redelivery_completed_after_a_rewrite_and_a_quarantine_reopen_keeps_the_newer_evidence(
        self, receipt_store: ReceiptStore, quarantined: EvidencePair
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        receipt_store.complete(
            holder,
            receipt_with_evidence(*quarantined, status=ReceiptStatus.QUARANTINED),
        )
        assert receipt_store.reopen(VERSION) is True
        complete_as_a_stale_redelivery(receipt_store)

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert evidence_of(final) == quarantined
        assert final.write_ordinal == 1
        assert (
            receipt_store.reopen_rewritten(VERSION, WriteEvidence(*quarantined))
            is False
        )
        assert receipts_of_object(receipt_store).final == (final,)
        assert listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED) == [
            final
        ]

    @pytest.mark.parametrize(
        ("rewritten_by", "completed_with"), FORMS_OF_THE_NEWER_SEQUENCER
    )
    def test_equal_sequencers_in_any_width_or_case_are_recorded_as_one_canonical_value(
        self,
        receipt_store: ReceiptStore,
        rewritten_by: Sequencer,
        completed_with: Sequencer,
    ) -> None:
        complete_before_and_after_a_rewrite(
            receipt_store,
            STORED_PAIR,
            WriteEvidence(rewritten_by, NEWER_LAST_MODIFIED),
            (completed_with, STORED_LAST_MODIFIED),
        )

        recorded = [
            receipt.sequencer.value
            for receipt in final_receipt_in_every_view(receipt_store)
            if receipt.sequencer is not None
        ]
        assert recorded == [CANONICAL_NEWER_SEQUENCER] * 3
        assert (
            receipt_store.reopen_rewritten(VERSION, WriteEvidence(rewritten_by))
            is False
        )

    @pytest.mark.parametrize(
        ("rewritten_by", "completed_with"), FORMS_OF_THE_NEWER_SEQUENCER
    )
    @pytest.mark.parametrize(
        ("rewritten_last_modified", "completed_last_modified"),
        FILLS_OF_A_LAST_MODIFIED_BY_THE_SAME_WRITE,
    )
    def test_a_completion_of_the_same_write_that_fills_a_last_modified_records_one_canonical_sequencer(
        self,
        receipt_store: ReceiptStore,
        rewritten_by: Sequencer,
        completed_with: Sequencer,
        rewritten_last_modified: datetime | None,
        completed_last_modified: datetime | None,
    ) -> None:
        complete_before_and_after_a_rewrite(
            receipt_store,
            STORED_PAIR,
            WriteEvidence(rewritten_by, rewritten_last_modified),
            (completed_with, completed_last_modified),
        )

        recorded = [
            (receipt.sequencer.value, receipt.last_modified)
            for receipt in final_receipt_in_every_view(receipt_store)
            if receipt.sequencer is not None
        ]
        assert recorded == [(CANONICAL_NEWER_SEQUENCER, NEWER_LAST_MODIFIED)] * 3
        assert (
            receipt_store.reopen_rewritten(VERSION, WriteEvidence(completed_with))
            is False
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    def test_equal_last_modified_instants_in_any_zone_are_recorded_as_one_canonical_instant(
        self, receipt_store: ReceiptStore
    ) -> None:
        rewritten_at = FRACTIONAL_LAST_MODIFIED + ONE_MICROSECOND
        complete_before_and_after_a_rewrite(
            receipt_store,
            (None, FRACTIONAL_LAST_MODIFIED.astimezone(NEW_YORK)),
            WriteEvidence(last_modified=rewritten_at),
            (None, rewritten_at.astimezone(NEW_YORK)),
        )

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert final.last_modified is not None
        assert final.last_modified.isoformat() == rewritten_at.isoformat()
        assert receipts_of_object(receipt_store).final == (final,)
        assert listed_receipts(receipt_store, INVENTORY, ReceiptStatus.COMMITTED) == [
            final
        ]

    def test_a_completion_by_a_holder_that_lost_its_lease_does_not_raise_the_newest_evidence(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        displaced, taker = take_over(receipt_store, clock)
        with pytest.raises(ReceiptFenced):
            receipt_store.complete(displaced, receipt_with_evidence(*NEWEST_PAIR))
        receipt_store.complete(taker, rewritable_receipt())

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert evidence_of(final) == STORED_PAIR
        assert receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE) is True

    def test_a_completion_with_a_receipt_of_another_version_does_not_raise_the_newest_evidence(
        self, receipt_store: ReceiptStore
    ) -> None:
        holder = acquired_claim(receipt_store)
        with pytest.raises(ReceiptFenced):
            receipt_store.complete(
                holder, receipt_with_evidence(*NEWEST_PAIR, version=OTHER_KEY_VERSION)
            )
        receipt_store.complete(holder, rewritable_receipt())

        final = final_receipt_of(receipt_store.claim(VERSION, LEASE))

        assert evidence_of(final) == STORED_PAIR
        assert receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE) is True

    def test_a_write_rewritten_by_its_last_modified_alone_is_not_rewritten_again_by_its_notification(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_before_and_after_a_rewrite(
            receipt_store,
            STORED_PAIR,
            WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
            (None, NEWER_LAST_MODIFIED),
        )

        replayed = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)

        assert replayed is False
        assert (
            ordinal_and_evidence_in_every_view(receipt_store)
            == [(1, (None, NEWER_LAST_MODIFIED))] * 3
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    def test_a_write_rewritten_by_its_sequencer_alone_is_not_rewritten_again_by_its_last_modified(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_before_and_after_a_rewrite(
            receipt_store,
            STORED_PAIR,
            WriteEvidence(NEWER_SEQUENCER),
            (NEWER_SEQUENCER, None),
        )

        replayed = receipt_store.reopen_rewritten(
            VERSION, WriteEvidence(last_modified=NEWER_LAST_MODIFIED)
        )

        assert replayed is False
        assert (
            ordinal_and_evidence_in_every_view(receipt_store)
            == [(1, (NEWER_SEQUENCER, None))] * 3
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    @pytest.mark.parametrize("deliveries", ORDERED_DELIVERIES_OF_ONE_WRITE)
    def test_the_deliveries_of_one_write_rewrite_the_generation_once_in_any_order(
        self, receipt_store: ReceiptStore, deliveries: list[WriteEvidence]
    ) -> None:
        first, *later = deliveries
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store, VERSION, first)
        while_in_flight = [
            receipt_store.reopen_rewritten(VERSION, delivery) for delivery in later
        ]
        receipt_store.complete(holder, receipt_after_rewrite(evidence=first))

        once_completed = [
            receipt_store.reopen_rewritten(VERSION, delivery) for delivery in later
        ]

        assert while_in_flight == [False] * len(later)
        assert once_completed == [False] * len(later)
        assert (
            ordinal_and_evidence_in_every_view(receipt_store)
            == [(1, (first.sequencer, first.last_modified))] * 3
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    @pytest.mark.parametrize(
        "deliveries", ORDERED_DELIVERIES_OF_ONE_WRITE_STARTING_WITH_A_SEQUENCER
    )
    def test_the_deliveries_of_one_write_rewrite_the_generation_once_when_the_completion_saw_the_whole_write(
        self, receipt_store: ReceiptStore, deliveries: list[WriteEvidence]
    ) -> None:
        first, *later = deliveries
        complete_before_and_after_a_rewrite(
            receipt_store, STORED_PAIR, first, NEWER_PAIR
        )

        replayed = [
            receipt_store.reopen_rewritten(VERSION, delivery) for delivery in later
        ]

        assert replayed == [False] * len(later)
        assert (
            ordinal_and_evidence_in_every_view(receipt_store) == [(1, NEWER_PAIR)] * 3
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    @pytest.mark.parametrize(
        "deliveries", ORDERED_DELIVERIES_OF_ONE_WRITE_STARTING_WITH_THE_RECONCILE
    )
    def test_the_deliveries_of_one_write_rewrite_the_generation_once_without_giving_a_sequencer_to_the_last_modified_of_the_reconcile(
        self, receipt_store: ReceiptStore, deliveries: list[WriteEvidence]
    ) -> None:
        first, *later = deliveries
        complete_before_and_after_a_rewrite(
            receipt_store, STORED_PAIR, first, NEWER_PAIR
        )

        replayed = [
            receipt_store.reopen_rewritten(VERSION, delivery) for delivery in later
        ]

        assert replayed == [False] * len(later)
        assert (
            ordinal_and_evidence_in_every_view(receipt_store)
            == [(1, (None, NEWER_LAST_MODIFIED))] * 3
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    @pytest.mark.parametrize("deliveries", ORDERED_DELIVERIES_OF_ONE_WRITE)
    def test_a_newer_write_rewrites_the_generation_again_after_the_deliveries_of_one_write(
        self, receipt_store: ReceiptStore, deliveries: list[WriteEvidence]
    ) -> None:
        first, *later = deliveries
        complete_rewritable(receipt_store)
        complete_after_rewrite(receipt_store, VERSION, evidence=first)
        for delivery in later:
            receipt_store.reopen_rewritten(VERSION, delivery)

        rewritten_again = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)

        reported = receipts_of_object(receipt_store)
        assert rewritten_again is True
        assert exact_forms(reported.in_flight) == exact_forms(
            [version_rewritten_by(VERSION, NEWEST_EVIDENCE)]
        )
        assert receipt_store.claim(VERSION, LEASE).write_ordinal == 2

    @pytest.mark.parametrize("rewritten_by", EACH_DELIVERY_OF_ONE_WRITE)
    def test_a_stale_redelivery_completed_after_a_rewrite_does_not_let_any_delivery_of_the_same_write_rewrite_again(
        self, receipt_store: ReceiptStore, rewritten_by: WriteEvidence
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store, VERSION, rewritten_by)
        complete_as_a_stale_redelivery(receipt_store)

        replayed = [
            receipt_store.reopen_rewritten(VERSION, delivery)
            for delivery in DELIVERIES_OF_ONE_WRITE
        ]

        assert replayed == [False] * len(DELIVERIES_OF_ONE_WRITE)
        assert (
            ordinal_and_evidence_in_every_view(receipt_store)
            == [(1, (rewritten_by.sequencer, rewritten_by.last_modified))] * 3
        )
        assert receipts_of_object(receipt_store).in_flight == ()

    @pytest.mark.parametrize("rewritten_by", EACH_DELIVERY_OF_ONE_WRITE)
    def test_a_stale_redelivery_completed_after_a_rewrite_and_a_quarantine_reopen_does_not_let_any_delivery_of_the_same_write_rewrite_again(
        self, receipt_store: ReceiptStore, rewritten_by: WriteEvidence
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store, VERSION, rewritten_by)
        receipt_store.complete(
            holder,
            receipt_with_evidence(
                rewritten_by.sequencer,
                rewritten_by.last_modified,
                status=ReceiptStatus.QUARANTINED,
            ),
        )
        assert receipt_store.reopen(VERSION) is True
        complete_as_a_stale_redelivery(receipt_store)

        replayed = [
            receipt_store.reopen_rewritten(VERSION, delivery)
            for delivery in DELIVERIES_OF_ONE_WRITE
        ]

        assert replayed == [False] * len(DELIVERIES_OF_ONE_WRITE)
        assert (
            ordinal_and_evidence_in_every_view(receipt_store)
            == [(1, (rewritten_by.sequencer, rewritten_by.last_modified))] * 3
        )

    def test_a_refused_completion_of_a_holder_that_lost_a_rewritten_generation_keeps_the_evidence_of_the_rewrite(
        self, receipt_store: ReceiptStore, clock: ManualClock
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)
        displaced, taker = take_over(receipt_store, clock)
        with pytest.raises(ReceiptFenced):
            receipt_store.complete(displaced, receipt_with_evidence(*NEWEST_PAIR))
        receipt_store.complete(taker, receipt_with_evidence())

        assert (
            ordinal_and_evidence_in_every_view(receipt_store) == [(1, NEWER_PAIR)] * 3
        )
        assert receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE) is False
        assert receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE) is True

    def test_a_refused_completion_with_a_receipt_of_another_version_keeps_the_evidence_of_the_rewrite(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        with pytest.raises(ReceiptFenced):
            receipt_store.complete(
                holder, receipt_with_evidence(*NEWEST_PAIR, version=OTHER_KEY_VERSION)
            )
        receipt_store.complete(holder, receipt_with_evidence())

        assert (
            ordinal_and_evidence_in_every_view(receipt_store) == [(1, NEWER_PAIR)] * 3
        )
        assert receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE) is False
        assert receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE) is True

    def test_evidence_refused_for_a_rewritten_generation_in_flight_is_not_remembered(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        holder = claim_after_rewrite(receipt_store)
        refused = receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE)
        receipt_store.complete(holder, receipt_with_evidence())

        assert refused is False
        assert (
            ordinal_and_evidence_in_every_view(receipt_store) == [(1, NEWER_PAIR)] * 3
        )
        assert receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE) is True

    def test_a_rewritten_generation_released_unfinished_keeps_the_evidence_of_the_rewrite_for_the_next_holder(
        self, receipt_store: ReceiptStore
    ) -> None:
        complete_rewritable(receipt_store)
        receipt_store.release(claim_after_rewrite(receipt_store))
        replayed = receipt_store.reopen_rewritten(VERSION, NEWER_EVIDENCE)
        next_holder = acquired_claim(receipt_store)
        receipt_store.complete(next_holder, rewritable_receipt())

        assert replayed is False
        assert next_holder.write_ordinal == 1
        assert (
            ordinal_and_evidence_in_every_view(receipt_store) == [(1, NEWER_PAIR)] * 3
        )
        assert receipt_store.reopen_rewritten(VERSION, NEWEST_EVIDENCE) is True

    @pytest.mark.parametrize(
        ("completed", "expected"), COMPLETIONS_BY_A_TAKEOVER_AFTER_A_REWRITE
    )
    def test_a_holder_that_took_over_a_rewritten_generation_is_recorded_with_the_newest_evidence_of_the_write_it_completed_with(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        completed: EvidencePair,
        expected: EvidencePair,
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(receipt_store)
        _, taker = take_over(receipt_store, clock)
        receipt_store.complete(taker, receipt_with_evidence(*completed))

        assert ordinal_and_evidence_in_every_view(receipt_store) == [(1, expected)] * 3
        assert receipts_of_object(receipt_store).in_flight == ()

    @pytest.mark.parametrize(
        ("completed", "expected"),
        COMPLETIONS_BY_A_TAKEOVER_AFTER_A_LAST_MODIFIED_ONLY_REWRITE,
    )
    def test_a_holder_that_took_over_a_generation_rewritten_by_its_last_modified_alone_never_gives_it_a_sequencer(
        self,
        receipt_store: ReceiptStore,
        clock: ManualClock,
        completed: EvidencePair,
        expected: EvidencePair,
    ) -> None:
        complete_rewritable(receipt_store)
        rewrite(
            receipt_store, VERSION, WriteEvidence(last_modified=NEWER_LAST_MODIFIED)
        )
        _, taker = take_over(receipt_store, clock)
        receipt_store.complete(taker, receipt_with_evidence(*completed))

        replayed = [
            receipt_store.reopen_rewritten(VERSION, delivery)
            for delivery in DELIVERIES_OF_ONE_WRITE
        ]

        assert replayed == [False] * len(DELIVERIES_OF_ONE_WRITE)
        assert ordinal_and_evidence_in_every_view(receipt_store) == [(1, expected)] * 3
        assert receipts_of_object(receipt_store).in_flight == ()
        assert receipt_store.reopen_rewritten(VERSION, LATEST_EVIDENCE) is True
