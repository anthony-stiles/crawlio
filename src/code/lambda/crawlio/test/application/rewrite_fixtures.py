import hashlib
import json
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import count

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashTiming,
    FailurePoint,
    Point,
    PortCall,
)
from crawlio.adapters.memory.object_store import sha256_checksum_of
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.application.ingest import DEFAULT_LEASE, IngestService
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_repair import PartitionRepair, RepairOutcome
from crawlio.application.schema_committer import SchemaCommitter
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    Envelope,
    EventOrigin,
    EventType,
    ObjectRejected,
    PartitionAvailable,
    RegisteredObject,
)
from crawlio.domain.identity import (
    ObjectChecksum,
    ObjectVersion,
    PartitionRef,
    Sequencer,
    WriteEvidence,
)
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import Claim, ClaimStatus, Receipt, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.clock import Clock
from crawlio.ports.errors import TransientError

from .application_fixtures import (
    INVENTORY_SCHEMA,
    NOW,
    Lake,
    partition_key,
    table_ref_of,
)
from .fate_fixtures import Scene
from .ingest_fixtures import (
    TABLE_REF,
    CountingCatalog,
    RecordingReceipts,
    do_nothing,
    probe_claim,
)
from .integrity_fixtures import (
    DATA,
    ETAG,
    REGION_VALUES,
    SHA256,
    ObservedObjects,
    Step,
    integrity_contract,
    notified,
    published_ids,
)

AWAITING_RECONCILE_APPLY = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="F2b: reconcile apply does not replay a rewritten object through ingest",
)

FILE_NAME = "part-0.parquet"
REWRITE_GAP = timedelta(seconds=30)
LEASE_EXPIRY = DEFAULT_LEASE + timedelta(seconds=1)
FIRST_DELIVERY = "message-1"
REDELIVERY = "message-2"
THIRD_DELIVERY = "message-3"
RECONCILE_RUN = "reconcile-run-1"
BARRIER_TIMEOUT_SECONDS = 10
GLUE_CALLS = tuple(call for call in PortCall if call.startswith("catalog."))
FILE_FINGERPRINT = INVENTORY_SCHEMA.fingerprint()


@dataclass(frozen=True, slots=True)
class Reopening:
    version: ObjectVersion
    evidence: WriteEvidence
    reopened: bool


def ignore_reopening(_reopening: Reopening) -> None:
    return None


@dataclass(frozen=True, slots=True)
class StagedIntent:
    write_ordinal: int
    envelope_ids: tuple[str, ...]
    intended_receipt: Receipt | None


@dataclass(frozen=True, slots=True)
class Calls:
    heads: int = 0
    checksum_heads: int = 0
    reads: int = 0
    opens: int = 0
    glue: int = 0

    def __sub__(self, earlier: Calls) -> Calls:
        return Calls(
            self.heads - earlier.heads,
            self.checksum_heads - earlier.checksum_heads,
            self.reads - earlier.reads,
            self.opens - earlier.opens,
            self.glue - earlier.glue,
        )


NO_CALLS = Calls()
IDENTIFYING_CALLS = {ETAG: NO_CALLS, SHA256: Calls(checksum_heads=1)}
CHECKSUM_HEADS_PER_REGISTRATION = {ETAG: 0, SHA256: 2}


class RewriteReceipts(RecordingReceipts):
    def __init__(self, wrapped: InMemoryReceiptStore) -> None:
        super().__init__(wrapped)
        self.claims: list[Claim] = []
        self.intents: list[StagedIntent] = []
        self.reopenings: list[Reopening] = []
        self.after_finalized_claim: Callable[[], None] = do_nothing
        self.after_reopening: Callable[[Reopening], None] = ignore_reopening
        self._atomic = threading.Lock()

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        claim = super().claim(version, lease)
        self.claims.append(claim)
        if claim.status is ClaimStatus.FINALIZED:
            self.after_finalized_claim()

        return claim

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        self.intents.append(
            StagedIntent(
                claim.write_ordinal,
                tuple(envelope.id for envelope in pending),
                intended_receipt,
            )
        )
        super().stage(claim, pending, intended_receipt)

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        with self._atomic:
            reopened = super().reopen_rewritten(version, evidence)
        reopening = Reopening(version, evidence, reopened)
        self.reopenings.append(reopening)
        self.after_reopening(reopening)

        return reopened

    def acquired_ordinals(self) -> list[int]:
        return [claim.write_ordinal for claim in self.claims if claim.is_acquired]


class ChangingObjects(ObservedObjects):
    def __init__(self, versioned: bool, clock: Clock) -> None:
        super().__init__(versioned, clock)
        self._checksum_heads = 0
        self._after_checksum_head: dict[int, Callable[[], None]] = {}

    def after_next_checksum_head(self, heads: int, action: Callable[[], None]) -> None:
        self._after_checksum_head[self._checksum_heads + heads] = action

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        described = super().head(version, with_checksum)
        if with_checksum:
            self._checksum_heads += 1
            action = self._after_checksum_head.pop(self._checksum_heads, None)
            if action is not None:
                action()

        return described


def checksum_of(mode: IntegrityMode, data: bytes) -> ObjectChecksum | None:
    return sha256_checksum_of(data) if mode is SHA256 else None


def sequencer_of(version: ObjectVersion) -> Sequencer | None:
    return None if version.sequencer is None else Sequencer(version.sequencer)


def write_evidence(written: ObjectVersion) -> WriteEvidence:
    return WriteEvidence(sequencer_of(written), written.last_modified)


def last_modified_evidence_leading(
    written: ObjectVersion, head_start: timedelta
) -> WriteEvidence:
    assert written.last_modified is not None, f"{written.key} has no last_modified"

    return WriteEvidence(last_modified=written.last_modified + head_start)


def publish_fails_second_time() -> FailurePoint:
    return FailurePoint(
        PortCall.SINK_PUBLISH,
        CrashTiming.BEFORE,
        TransientError("publish", "SlowDown"),
        occurrence=2,
    )


def reopen_response_is_lost() -> FailurePoint:
    return FailurePoint(
        PortCall.RECEIPTS_REOPEN_REWRITTEN,
        CrashTiming.AFTER,
        TransientError("reopen", "SlowDown"),
    )


def announcement_of(
    contract: TableContract,
    version: ObjectVersion,
    rows: int = 3,
    write_ordinal: int = 0,
) -> str:
    announcement = PartitionAvailable(
        partition=PartitionRef(
            table_ref_of(contract), contract.layout.names, REGION_VALUES
        ),
        location=PartitionContents.directory_of(contract, REGION_VALUES),
        objects=(
            RegisteredObject(
                version, RecordCount.exact(rows), write_ordinal=write_ordinal
            ),
        ),
        occurred_at=NOW,
    )

    return announcement.event_id


def rejection_of(version: ObjectVersion, write_ordinal: int = 0) -> str:
    return ObjectRejected.checksum_missing(
        TABLE_REF, version, NOW, write_ordinal=write_ordinal
    ).event_id


def golden_id(event_type: EventType, *identifying_fields: object) -> str:
    identity = [event_type.value, TABLE_REF.qualified_name, *identifying_fields]
    encoded = json.dumps(identity, separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


def golden_announcement_id(version: ObjectVersion, token: str) -> str:
    return golden_id(
        EventType.PARTITION_AVAILABLE,
        list(REGION_VALUES),
        [[version.key.uri, token]],
    )


def golden_rejection_id(version: ObjectVersion, token: str) -> str:
    return golden_id(EventType.OBJECT_REJECTED, [version.key.uri, token])


def announcement_ids(lake: Lake) -> list[str]:
    return published_ids(lake, EventType.PARTITION_AVAILABLE)


def rejection_ids(lake: Lake) -> list[str]:
    return published_ids(lake, EventType.OBJECT_REJECTED)


def announcement_origins(lake: Lake) -> list[EventOrigin]:
    return [
        envelope.origin
        for envelope in lake.sink.published
        if envelope.type is EventType.PARTITION_AVAILABLE
    ]


def without_completion(receipt: Receipt) -> Receipt:
    return replace(receipt, completed_at=None)


class Rewriting:
    def __init__(
        self,
        mode: IntegrityMode = ETAG,
        *,
        versioned: bool = False,
        failures: Sequence[Point] = (),
    ) -> None:
        self.mode = mode
        self.contract = integrity_contract("inventory", mode)
        self.lake = Lake.create()
        self.objects = ChangingObjects(versioned, self.lake.clock)
        self.catalog = CountingCatalog()
        self.lake.objects = self.objects
        self.lake.catalog = self.catalog
        self.lake.owned = OwnedCatalog(self.catalog, self.contract.deployment)
        self.lake.create_table(self.contract)
        self.plan = CrashPlan(*failures)
        self.receipts = RewriteReceipts(self.lake.receipts)
        self.service = self.serve()
        self.key = partition_key(self.contract, REGION_VALUES, FILE_NAME)
        self._sequences = count(1)

    @property
    def is_sha256(self) -> bool:
        return self.mode is SHA256

    def serve(self) -> IngestService:
        return Scene._serve(self.lake, self.plan, self.receipts, (), self.contract)

    def next_sequencer(self) -> str:
        return f"{next(self._sequences):016X}"

    def write(
        self,
        data: bytes = DATA,
        *,
        sequencer: str | None = None,
        checksummed: bool = True,
    ) -> ObjectVersion:
        self.lake.clock.advance(REWRITE_GAP)
        checksum = checksum_of(self.mode, data) if checksummed else None
        written = self.objects.put(self.key, data, checksum)

        return replace(written, sequencer=sequencer or self.next_sequencer())

    def remove(self) -> None:
        self.objects.delete(self.key)

    def overwrite_with(self, data: bytes) -> ObjectVersion:
        self.lake.clock.advance(REWRITE_GAP)

        return self.objects.put(self.key, data, checksum_of(self.mode, data))

    def overwrite_after_checksum_heads(self, heads: int, data: bytes = DATA) -> None:
        def overwrite() -> None:
            self.overwrite_with(data)

        self.objects.after_next_checksum_head(heads, overwrite)

    def settle_by_reconcile(
        self, delivered: ObjectVersion, rewrite: ObjectVersion
    ) -> Receipt:
        version = self.identified(delivered)
        listed = replace(version, sequencer=None, last_modified=rewrite.last_modified)
        reopened = self.lake.receipts.reopen_rewritten(
            version, WriteEvidence(last_modified=rewrite.last_modified)
        )
        assert reopened, "the reconcile stand-in did not reopen the generation"
        claim = self.lake.receipts.claim(listed, DEFAULT_LEASE)
        assert claim.write_ordinal == 1, "the reconcile stand-in did not win the claim"
        reconciled = replace(
            self.committed_receipt(rewrite, write_ordinal=1),
            version=listed,
            sequencer=None,
        )
        self.lake.receipts.complete(claim, reconciled)

        return reconciled

    def deliver(
        self, written: ObjectVersion, correlation_id: str = FIRST_DELIVERY
    ) -> IngestOutcome:
        return self.deliver_verbatim(notified(written), correlation_id)

    def deliver_verbatim(
        self,
        notification: ObjectVersion,
        correlation_id: str = FIRST_DELIVERY,
        service: IngestService | None = None,
    ) -> IngestOutcome:
        event = self.lake.created(notification, correlation_id)

        return self._handle(event, self.service if service is None else service)

    def deliver_batch(
        self, *notifications: ObjectVersion, correlation_id: str = FIRST_DELIVERY
    ) -> list[IngestOutcome]:
        events = [
            self.lake.created(notification, f"{correlation_id}-{n}")
            for n, notification in enumerate(notifications, 1)
        ]
        outcomes = self.service.handle_batch(events)

        return [outcomes[event] for event in events]

    def deliver_concurrently(
        self, notification: ObjectVersion, workers: int
    ) -> list[IngestOutcome]:
        services = [self.serve() for _ in range(workers)]
        with ThreadPoolExecutor(workers) as pool:
            futures = [
                pool.submit(self.deliver_verbatim, notification, f"worker-{n}", service)
                for n, service in enumerate(services, 1)
            ]

            return [future.result() for future in futures]

    def meet_after_finalized_claims(self, workers: int) -> None:
        barrier = threading.Barrier(workers, timeout=BARRIER_TIMEOUT_SECONDS)

        def meet() -> None:
            barrier.wait()

        self.receipts.after_finalized_claim = meet

    def reconcile(self) -> RepairOutcome:
        directory = PartitionContents.directory_of(self.contract, REGION_VALUES)
        item = ReconcileItem(
            TABLE_REF, REGION_VALUES, ReconcileAction.REGISTER, directory, True
        )

        return self._repair().apply(item, RECONCILE_RUN)

    def seed(
        self,
        written: ObjectVersion,
        stored: WriteEvidence | None,
        status: ReceiptStatus = ReceiptStatus.COMMITTED,
    ) -> ObjectVersion:
        stored_sequencer = None if stored is None else stored.sequencer
        version = replace(
            self.identified(written),
            sequencer=None if stored_sequencer is None else stored_sequencer.value,
        )
        receipt = Receipt(
            version,
            status,
            table=TABLE_REF,
            sequencer=stored_sequencer,
            last_modified=None if stored is None else stored.last_modified,
        )
        self.lake.receipts.complete(
            self.lake.receipts.claim(version, DEFAULT_LEASE), receipt
        )

        return version

    def seed_moment_only_mark_claimed_under(
        self, written: ObjectVersion, claimed_sequencer: str
    ) -> ObjectVersion:
        version = replace(self.identified(written), sequencer=claimed_sequencer)
        receipt = Receipt(
            version,
            ReceiptStatus.COMMITTED,
            table=TABLE_REF,
            sequencer=None,
            last_modified=written.last_modified,
        )
        self.lake.receipts.complete(
            self.lake.receipts.claim(version, DEFAULT_LEASE), receipt
        )

        return version

    def identified(self, written: ObjectVersion) -> ObjectVersion:
        return replace(notified(written), checksum=written.checksum)

    def expire_leases(self) -> None:
        self.lake.clock.advance(LEASE_EXPIRY)

    def calls(self) -> Calls:
        steps = [call.step for call in self.objects.calls()]

        return Calls(
            heads=steps.count(Step.HEAD),
            checksum_heads=steps.count(Step.CHECKSUM_HEAD),
            reads=steps.count(Step.READ),
            opens=self.plan.calls_to(PortCall.OBJECTS_OPEN),
            glue=sum(self.plan.calls_to(call) for call in GLUE_CALLS),
        )

    def final_receipt(self, version: ObjectVersion) -> Receipt | None:
        return probe_claim(self.lake, version).final_receipt

    def stored_receipt(self, version: ObjectVersion) -> Receipt:
        receipt = self.final_receipt(version)
        assert receipt is not None, f"{version.generation} has no final receipt"

        return without_completion(receipt)

    def probe(self, version: ObjectVersion) -> Claim:
        return probe_claim(self.lake, version)

    def committed_receipt(
        self, written: ObjectVersion, *, rows: int = 3, write_ordinal: int = 0
    ) -> Receipt:
        return Receipt(
            version=written,
            status=ReceiptStatus.COMMITTED,
            partition=PartitionRef(
                TABLE_REF, self.contract.layout.names, REGION_VALUES
            ),
            fingerprint=FILE_FINGERPRINT,
            record_count=RecordCount.exact(rows),
            table=TABLE_REF,
            sequencer=sequencer_of(written),
            last_modified=written.last_modified,
            write_ordinal=write_ordinal,
        )

    def rejected_receipt(
        self, written: ObjectVersion, *, write_ordinal: int = 0
    ) -> Receipt:
        return Receipt(
            version=written,
            status=ReceiptStatus.REJECTED,
            table=TABLE_REF,
            sequencer=sequencer_of(written),
            last_modified=written.last_modified,
            write_ordinal=write_ordinal,
        )

    def deliver_removal(self, correlation_id: str = REDELIVERY) -> IngestOutcome:
        event = self.lake.removed(self.key, correlation_id)

        return self._handle(event, self.service)

    def when_reopened(self, action: Callable[[Reopening], None]) -> None:
        self.receipts.after_reopening = action

    def overwrite_when_reopened(self, data: bytes) -> None:
        def overwrite(_reopening: Reopening) -> None:
            self.overwrite_with(data)

        self.when_reopened(overwrite)

    def competing_claim(self, reopening: Reopening) -> None:
        competitor = self.lake.receipts.claim(reopening.version, DEFAULT_LEASE)
        assert competitor.is_acquired, "the competing worker did not win the claim"

    def competing_reopen(self, version: ObjectVersion, evidence: WriteEvidence) -> None:
        def reopen_first() -> None:
            self.lake.receipts.reopen_rewritten(version, evidence)

        self.receipts.after_finalized_claim = reopen_first

    def _handle(self, event: ObjectEvent, service: IngestService) -> IngestOutcome:
        return service.handle_batch([event])[event]

    def _repair(self) -> PartitionRepair:
        lake = self.lake
        registry = lake.registry(self.contract)
        tables = TableCache(lake.owned)

        return PartitionRepair(
            registry,
            lake.objects,
            PartitionContents(lake.objects, registry),
            InspectorFactory(PyArrowFooterDecoder()),
            SchemaCommitter(lake.owned, tables, lake.state, lake.archive, lake.clock),
            PartitionRegistrar(lake.owned, lake.state, lake.clock),
            lake.owned,
            lake.state,
            SinkRouter([SinkRoute(lake.sink)]),
            lake.envelopes,
            lake.clock,
        )
