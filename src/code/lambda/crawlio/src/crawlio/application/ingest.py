from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta

from crawlio.application.event_delivery import EventDelivery
from crawlio.application.ingest_history import (
    ReceiptHistory,
    seen_as_late_as,
    write_of,
    written_after,
)
from crawlio.application.ingest_registration import TableRegistration
from crawlio.application.ingest_work import (
    OBJECT_FATES,
    OUTCOME_OF_UNAVAILABLE_CLAIM,
    STAGING_FAILURES,
    UNCLASSIFIED_FAILURES,
    CommittedWork,
    DeliveryWork,
    FailureOutcomes,
    IngestOutcome,
    InspectedWork,
    LocatedWork,
    ObjectWork,
    ReplayWork,
    RepublishOutcome,
    grouped,
    outcome_of_failure,
    outcome_of_failures,
    table_of,
)
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.object_integrity import (
    FencedInspection,
    FencedRejection,
    ObjectIntegrity,
)
from crawlio.application.parallel_inspection import ParallelInspection
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_removal import PartitionRemoval
from crawlio.application.schema_committer import CommitDecision, SchemaCommitter
from crawlio.application.sink_router import RoutedPublish, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.config.registry import ContractRegistry, LocatedObject, MisplacedObject
from crawlio.domain.contract import TableContract
from crawlio.domain.events import (
    DomainEvent,
    Envelope,
    EnvelopeFactory,
    EventOrigin,
    EventType,
    LayoutViolation,
    ObjectRejected,
)
from crawlio.domain.identity import ObjectVersion, WriteEvidence
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import Claim, Receipt, ReceiptStatus
from crawlio.formats.inspection import InspectionError
from crawlio.ports.clock import Clock
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.receipt_store import ReceiptFenced, ReceiptStore

__all__ = [
    "DEFAULT_LEASE",
    "DEFAULT_MAX_WORKERS",
    "IngestError",
    "IngestOutcome",
    "IngestService",
    "RepublishOutcome",
]

DEFAULT_LEASE = timedelta(minutes=15)
DEFAULT_MAX_WORKERS = 8

STATUS_OF_UNREGISTERED_DECISION = {
    CommitDecision.QUARANTINED: ReceiptStatus.QUARANTINED,
    CommitDecision.TABLE_MISSING: ReceiptStatus.QUARANTINED,
    CommitDecision.NOT_OWNED: ReceiptStatus.IGNORED,
}


class IngestError(ValueError):
    pass


class IngestService:
    def __init__(
        self,
        registry: ContractRegistry,
        receipts: ReceiptStore,
        objects: ObjectStore,
        inspectors: InspectorFactory,
        tables: TableCache,
        committer: SchemaCommitter,
        registrar: PartitionRegistrar,
        removal: PartitionRemoval,
        router: SinkRouter,
        envelopes: EnvelopeFactory,
        clock: Clock,
        lease: timedelta = DEFAULT_LEASE,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        if max_workers < 1:
            raise IngestError(f"max_workers must be at least 1, got {max_workers}")
        if lease <= timedelta(0):
            raise IngestError(f"lease must be positive, got {lease}")
        self._registry = registry
        self._receipts = receipts
        self._tables = tables
        self._committer = committer
        self._removal = removal
        self._delivery = EventDelivery(router, envelopes)
        self._clock = clock
        self._lease = lease
        self._integrity = ObjectIntegrity(objects, inspectors)
        self._objects = objects
        self._inspection = ParallelInspection(self._integrity, max_workers)
        self._registration = TableRegistration(registrar, self._delivery, clock)

    def handle_batch(
        self,
        events: Sequence[ObjectEvent],
        origin: EventOrigin = EventOrigin.NOTIFICATION,
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        self._tables.clear()
        works = [ObjectWork(event, origin) for event in dict.fromkeys(events)]
        creations = [work for work in works if not work.is_removal]
        removals = [work for work in works if work.is_removal]
        located = self._identify(self._resolve(creations))
        claimed = self._claim(located)
        inspected = self._inspect(claimed)
        self._register(self._commit(inspected))
        self._remove(removals)
        self._stage(works)
        self._retry_undelivered(works, self._publish(works))
        self._confirm(works)
        self._complete(works)

        return {work.event: work.outcome for work in works}

    def republish(
        self, versions: Sequence[ObjectVersion]
    ) -> Mapping[ObjectVersion, RepublishOutcome]:
        works = [ReplayWork(version) for version in dict.fromkeys(versions)]
        self._reclaim(works)
        self._retry_undelivered(works, self._publish(works))
        self._confirm(works)
        self._complete(works)

        return {work.version: work.republish_outcome for work in works}

    def _resolve(self, creations: Sequence[ObjectWork]) -> list[LocatedWork]:
        located: list[LocatedWork] = []
        for work in creations:
            with self._isolating(work):
                item = self._locate(work)
                if item is not None:
                    located.append(item)

        return located

    def _locate(self, work: ObjectWork) -> LocatedWork | None:
        event = work.event
        resolution = self._registry.resolve(event.key.bucket, event.key.key)
        match resolution, event.version:
            case LocatedObject() as located, ObjectVersion() as version:
                return LocatedWork(work, version, located)
            case MisplacedObject() as misplaced, _:
                self._announce_violation(work, misplaced)
            case _:
                work.outcome = IngestOutcome.IGNORED

        return None

    def _identify(self, located: Sequence[LocatedWork]) -> list[LocatedWork]:
        identified: list[LocatedWork] = []
        for item in located:
            with self._isolating(item.work, classifying=OBJECT_FATES):
                known = self._identified(item)
                if known is not None:
                    identified.append(known)

        return identified

    def _identified(self, item: LocatedWork) -> LocatedWork | None:
        if item.consults_receipt_history:
            history = ReceiptHistory(
                self._receipts.receipts_for_object(item.version.key), item.version
            )
            if history.is_finalized:
                item.work.outcome = IngestOutcome.DUPLICATE
                return None
            stored = history.in_flight_version
            if stored is not None:
                return replace(item, version=stored)
        version = self._integrity.identify(item.contract, item.version)

        return replace(item, version=version)

    def _announce_violation(self, work: ObjectWork, misplaced: MisplacedObject) -> None:
        event = work.event
        violation = LayoutViolation(
            table_of(misplaced.contract), event.key, misplaced.reason, event.occurred_at
        )
        work.envelopes = self._wrap(work, (violation,), misplaced.contract)
        work.outcome = IngestOutcome.LAYOUT_VIOLATION

    def _claim(self, located: Sequence[LocatedWork]) -> list[LocatedWork]:
        claimed: list[LocatedWork] = []
        for item in self._newest_of_each_version(located):
            with self._isolating(item.work):
                if self._acquire(item):
                    claimed.append(item)

        return claimed

    @staticmethod
    def _newest_of_each_version(located: Sequence[LocatedWork]) -> list[LocatedWork]:
        newest: dict[ObjectVersion, LocatedWork] = {}
        for item in located:
            held = newest.get(item.version)
            newest[item.version] = (
                item if held is None else IngestService._newer_of(held, item)
            )

        return list(newest.values())

    @staticmethod
    def _newer_of(held: LocatedWork, item: LocatedWork) -> LocatedWork:
        kept, dropped = (
            (item, held) if written_after(item.version, held.version) else (held, item)
        )
        dropped.work.outcome = IngestOutcome.DUPLICATE

        return replace(kept, version=seen_as_late_as(kept.version, dropped.version))

    def _acquire(self, item: LocatedWork) -> bool:
        claim = self._claim_current_write(item)
        if self._is_unavailable(item.work, claim):
            return False
        item.work.claim = claim
        if claim.has_pending:
            self._replay(item.work, claim, item.replayed_receipt(claim))
            return False
        if self._integrity.lacks_checksum(item.contract, item.version):
            self._reject_unchecked(item)
            return False

        return True

    def _claim_current_write(self, item: LocatedWork) -> Claim:
        claim = self._receipts.claim(item.version, self._lease)
        finalized = claim.final_receipt
        if finalized is None or not item.version.generation_can_repeat:
            return claim
        evidence = self._write_evidence(item, finalized)
        rewritten = (
            evidence is not None
            and finalized.is_rewritten_by(evidence)
            and self._receipts.reopen_rewritten(item.version, evidence)
        )

        return self._receipts.claim(item.version, self._lease) if rewritten else claim

    def _write_evidence(
        self, item: LocatedWork, finalized: Receipt
    ) -> WriteEvidence | None:
        notified = write_of(item.version)
        if notified is not None and finalized.sequencer is not None:
            return WriteEvidence(notified, item.version.last_modified)
        if finalized.last_modified is None:
            return None
        last_modified = self._current_last_modified(item)
        if last_modified is None:
            return None

        return WriteEvidence(notified, last_modified)

    def _current_last_modified(self, item: LocatedWork) -> datetime | None:
        if item.is_checksummed:
            return item.version.last_modified
        try:
            return self._objects.head(item.version).last_modified
        except tuple(OBJECT_FATES):
            return None

    @staticmethod
    def _is_unavailable(work: DeliveryWork, claim: Claim) -> bool:
        outcome = OUTCOME_OF_UNAVAILABLE_CLAIM.get(claim.status)
        if outcome is None:
            return False
        work.outcome = outcome

        return True

    @staticmethod
    def _replay(work: DeliveryWork, claim: Claim, receipt: Receipt) -> None:
        work.envelopes = claim.pending
        work.conclude(receipt)

    def _reclaim(self, works: Sequence[ReplayWork]) -> None:
        for work in works:
            with self._isolating(work):
                self._reclaim_one(work)

    def _reclaim_one(self, work: ReplayWork) -> None:
        claim = self._receipts.claim(work.version, self._lease)
        if self._is_unavailable(work, claim):
            return
        work.claim = claim
        if claim.has_pending:
            self._replay(work, claim, work.replayed_receipt(claim))
            return
        self._give_up(work)
        work.is_unstaged = True

    def _inspect(self, claimed: Sequence[LocatedWork]) -> list[InspectedWork]:
        futures = self._inspection.inspect_all(claimed)
        inspected: list[InspectedWork] = []
        for item, future in zip(claimed, futures, strict=True):
            with self._isolating(item.work):
                result = self._inspected(item, future)
                if result is not None:
                    inspected.append(result)

        return inspected

    def _inspected(
        self, item: LocatedWork, future: Future[FencedInspection]
    ) -> InspectedWork | None:
        try:
            return item.inspected(future.result())
        except FencedRejection as rejection:
            self._reject(item.fenced(rejection.last_modified), rejection)
        except tuple(OBJECT_FATES) as fate:
            item.conclude_fate(fate)

        return None

    def _reject(self, item: LocatedWork, error: InspectionError) -> None:
        rejected = ObjectRejected(
            item.table,
            item.version,
            str(error),
            self._clock.now(),
            write_ordinal=item.write_ordinal,
        )
        self._conclude_rejected(item, rejected)

    def _reject_unchecked(self, item: LocatedWork) -> None:
        rejected = ObjectRejected.checksum_missing(
            item.table,
            item.version,
            self._clock.now(),
            write_ordinal=item.write_ordinal,
        )
        self._conclude_rejected(item, rejected)

    def _conclude_rejected(self, item: LocatedWork, rejected: ObjectRejected) -> None:
        item.work.envelopes = self._wrap(item.work, (rejected,), item.contract)
        item.work.conclude(item.receipt(ReceiptStatus.REJECTED))

    def _commit(self, inspected: Sequence[InspectedWork]) -> list[CommittedWork]:
        committed: list[CommittedWork] = []
        for item in inspected:
            with self._isolating(item.work):
                registering = self._commit_schema(item)
                if registering is not None:
                    committed.append(registering)

        return committed

    def _commit_schema(self, item: InspectedWork) -> CommittedWork | None:
        commit = self._committer.commit(
            item.contract, item.inspection.schema, item.version
        )
        item.work.envelopes = self._wrap(item.work, commit.events, item.contract)
        if commit.decision.registers_data and commit.table is not None:
            return item.committed(commit.table)
        self._settle_unregistered(item, commit.decision)

        return None

    def _settle_unregistered(
        self, item: InspectedWork, decision: CommitDecision
    ) -> None:
        status = STATUS_OF_UNREGISTERED_DECISION.get(decision)
        if status is None:
            self._give_up(item.work)
            return
        item.work.conclude(item.receipt(status))

    def _register(self, committed: Sequence[CommittedWork]) -> None:
        for group in grouped(committed, lambda item: item.table).values():
            with self._isolating(*(item.work for item in group)):
                self._registration.register(group)

    def _remove(self, removals: Sequence[ObjectWork]) -> None:
        for work in removals:
            with self._isolating(work):
                self._remove_one(work)

    def _remove_one(self, work: ObjectWork) -> None:
        removal = self._removal.handle(work.event)
        work.removal = removal
        work.outcome = IngestOutcome(removal.outcome)
        if removal.contract is not None:
            work.envelopes = self._wrap(work, removal.events, removal.contract)

    def _stage(self, works: Sequence[ObjectWork]) -> None:
        for work in works:
            with self._isolating(work, classifying=STAGING_FAILURES):
                self._stage_one(work)

    def _stage_one(self, work: ObjectWork) -> None:
        claim = work.claim
        if claim is None or claim.has_pending or not work.envelopes:
            return
        self._receipts.stage(claim, work.envelopes, work.receipt)

    def _publish(self, works: Sequence[DeliveryWork]) -> RoutedPublish:
        envelopes = [envelope for work in works for envelope in work.envelopes]

        return self._delivery.publish_detailed(self._announcements_last(envelopes))

    @staticmethod
    def _announcements_last(envelopes: Sequence[Envelope]) -> list[Envelope]:
        return sorted(
            envelopes,
            key=lambda envelope: envelope.type is EventType.PARTITION_AVAILABLE,
        )

    def _retry_undelivered(
        self, works: Sequence[DeliveryWork], published: RoutedPublish
    ) -> None:
        failed_ids = published.result.failed_ids
        for work in works:
            with self._isolating(work):
                if work.carries_any(failed_ids):
                    errors = published.errors_affecting(work.envelope_ids)
                    self._give_up(work, outcome_of_failures(errors))

    def _confirm(self, works: Sequence[DeliveryWork]) -> None:
        self._confirm_schema_changes(works)
        self._confirm_removals(works)

    def _confirm_schema_changes(self, works: Sequence[DeliveryWork]) -> None:
        changes = [change for work in works for change in work.carried_schema_changes()]
        for table, group in grouped(changes, lambda change: change.table).items():
            covered = dict.fromkeys(change.work for change in group)
            with self._isolating(*covered):
                self._committer.confirm_delivered(
                    table, {change.event_id for change in group}
                )

    def _confirm_removals(self, works: Sequence[DeliveryWork]) -> None:
        for work in works:
            if work.removal is not None:
                with self._isolating(work):
                    self._removal.confirm(work.removal)

    def _complete(self, works: Sequence[DeliveryWork]) -> None:
        for work in works:
            with self._isolating(work):
                self._complete_one(work)

    def _complete_one(self, work: DeliveryWork) -> None:
        if work.claim is not None and work.receipt is not None:
            self._receipts.complete(work.claim, work.receipt)

    def _wrap(
        self,
        work: ObjectWork,
        events: Sequence[DomainEvent],
        contract: TableContract,
    ) -> tuple[Envelope, ...]:
        return self._delivery.wrap(events, work.provenance(contract))

    @contextmanager
    def _isolating(
        self,
        *works: DeliveryWork,
        classifying: FailureOutcomes = UNCLASSIFIED_FAILURES,
    ) -> Iterator[None]:
        try:
            yield
        except Exception as failure:
            outcome = outcome_of_failure(failure, classifying)
            for work in works:
                self._give_up(work, outcome)

    def _give_up(
        self, work: DeliveryWork, outcome: IngestOutcome = IngestOutcome.RETRY
    ) -> None:
        held = work.give_up(outcome)
        if held is not None:
            with suppress(ReceiptFenced):
                self._receipts.release(held)
