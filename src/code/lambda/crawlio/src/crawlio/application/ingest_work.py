from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from itertools import chain
from typing import Self

from crawlio.application.event_delivery import Provenance
from crawlio.application.ingest_history import write_of
from crawlio.application.object_integrity import FencedInspection
from crawlio.application.partition_removal import Removal
from crawlio.config.registry import LocatedObject
from crawlio.domain.catalog import CatalogTable, PartitionValues
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import Envelope, EventOrigin, EventType, RegisteredObject
from crawlio.domain.identity import ObjectVersion, PartitionRef, TableRef
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.state import Claim, ClaimStatus, Receipt, ReceiptStatus
from crawlio.formats.inspection import InspectionResult
from crawlio.ports.byte_source import ObjectGenerationChanged, ObjectRemoved
from crawlio.ports.errors import OperatorActionRequired, TransientError
from crawlio.ports.receipt_store import StagedEnvelopesTooLarge


class Disposition(StrEnum):
    TERMINAL = "terminal"
    RETRY = "retry"
    POISON = "poison"


class IngestOutcome(StrEnum):
    IGNORED = "ignored"
    DUPLICATE = "duplicate"
    REGISTERED = "registered"
    QUARANTINED = "quarantined"
    REJECTED = "rejected"
    NOT_OWNED = "not_owned"
    RETRY = "retry"
    BUSY = "busy"
    LAYOUT_VIOLATION = "layout_violation"
    MARKED_EMPTY = "marked_empty"
    REMOVED = "removed"
    SUPERSEDED = "superseded"
    OBJECT_REMOVED = "object_removed"
    POISONED = "poisoned"

    @property
    def disposition(self) -> Disposition:
        match self:
            case IngestOutcome.RETRY | IngestOutcome.BUSY:
                return Disposition.RETRY
            case IngestOutcome.POISONED:
                return Disposition.POISON
            case _:
                return Disposition.TERMINAL


OUTCOME_OF_RECEIPT_STATUS = {
    ReceiptStatus.COMMITTED: IngestOutcome.REGISTERED,
    ReceiptStatus.QUARANTINED: IngestOutcome.QUARANTINED,
    ReceiptStatus.REJECTED: IngestOutcome.REJECTED,
    ReceiptStatus.IGNORED: IngestOutcome.NOT_OWNED,
    ReceiptStatus.SUPERSEDED: IngestOutcome.SUPERSEDED,
    ReceiptStatus.REMOVED: IngestOutcome.OBJECT_REMOVED,
}
RECEIPT_STATUS_OF_OUTCOME = {
    outcome: status for status, outcome in OUTCOME_OF_RECEIPT_STATUS.items()
}
OUTCOME_OF_UNAVAILABLE_CLAIM = {
    ClaimStatus.FINALIZED: IngestOutcome.DUPLICATE,
    ClaimStatus.BUSY: IngestOutcome.BUSY,
}


class RepublishOutcome(StrEnum):
    REPUBLISHED = "republished"
    ALREADY_FINAL = "already_final"
    BUSY = "busy"
    NOT_STAGED = "not_staged"
    FAILED = "failed"


REPUBLISH_OUTCOME_OF_INGEST = {
    IngestOutcome.DUPLICATE: RepublishOutcome.ALREADY_FINAL,
    IngestOutcome.BUSY: RepublishOutcome.BUSY,
    IngestOutcome.RETRY: RepublishOutcome.FAILED,
    IngestOutcome.POISONED: RepublishOutcome.FAILED,
}


type FailureOutcomes = Mapping[type[Exception], IngestOutcome]

PORT_FAILURES: FailureOutcomes = {
    TransientError: IngestOutcome.RETRY,
    OperatorActionRequired: IngestOutcome.POISONED,
}
OBJECT_FATES: FailureOutcomes = {
    ObjectGenerationChanged: IngestOutcome.SUPERSEDED,
    ObjectRemoved: IngestOutcome.OBJECT_REMOVED,
}
STAGING_FAILURES: FailureOutcomes = {
    StagedEnvelopesTooLarge: IngestOutcome.POISONED,
}
UNCLASSIFIED_FAILURES: FailureOutcomes = {}


def outcome_of_failure(
    failure: Exception, classified: FailureOutcomes
) -> IngestOutcome:
    return next(
        (
            outcome
            for failure_type, outcome in chain(
                classified.items(), PORT_FAILURES.items()
            )
            if isinstance(failure, failure_type)
        ),
        IngestOutcome.RETRY,
    )


def outcome_of_failures(failures: Iterable[Exception]) -> IngestOutcome:
    outcomes = {
        outcome_of_failure(failure, UNCLASSIFIED_FAILURES) for failure in failures
    }
    if IngestOutcome.POISONED in outcomes:
        return IngestOutcome.POISONED

    return IngestOutcome.RETRY


STATUS_OF_STAGED_TYPE = (
    (EventType.OBJECT_REJECTED, ReceiptStatus.REJECTED),
    (EventType.PARTITION_AVAILABLE, ReceiptStatus.COMMITTED),
    (EventType.SCHEMA_QUARANTINED, ReceiptStatus.QUARANTINED),
)


def table_of(contract: TableContract) -> TableRef:
    return TableRef(contract.database, contract.name)


def table_of_envelope(envelope: Envelope) -> TableRef:
    return TableRef(envelope.database, envelope.table)


def replayed_status(staged: Iterable[Envelope]) -> ReceiptStatus:
    staged_types = {envelope.type for envelope in staged}

    return next(
        (
            status
            for event_type, status in STATUS_OF_STAGED_TYPE
            if event_type in staged_types
        ),
        ReceiptStatus.COMMITTED,
    )


def replayed_receipt_of(claim: Claim, table: TableRef) -> Receipt:
    if claim.intended_receipt is not None:
        return claim.intended_receipt

    return Receipt(
        claim.version,
        replayed_status(claim.pending),
        table=table,
        sequencer=write_of(claim.version),
        last_modified=claim.version.last_modified,
        write_ordinal=claim.write_ordinal,
    )


def grouped[Key, Item](
    items: Iterable[Item], key_of: Callable[[Item], Key]
) -> dict[Key, list[Item]]:
    groups: dict[Key, list[Item]] = {}
    for item in items:
        groups.setdefault(key_of(item), []).append(item)

    return groups


@dataclass(slots=True, eq=False, kw_only=True)
class DeliveryWork:
    outcome: IngestOutcome = IngestOutcome.RETRY
    claim: Claim | None = None
    envelopes: tuple[Envelope, ...] = ()
    receipt: Receipt | None = None
    removal: Removal | None = None

    def conclude(self, receipt: Receipt) -> None:
        self.receipt = receipt
        self.outcome = OUTCOME_OF_RECEIPT_STATUS[receipt.status]

    @property
    def envelope_ids(self) -> frozenset[str]:
        return frozenset(envelope.id for envelope in self.envelopes)

    def carries_any(self, envelope_ids: frozenset[str]) -> bool:
        return not self.envelope_ids.isdisjoint(envelope_ids)

    def carried_schema_changes(self) -> tuple[CarriedSchemaChange, ...]:
        return tuple(
            CarriedSchemaChange(self, table_of_envelope(envelope), envelope.id)
            for envelope in self.envelopes
            if envelope.type is EventType.SCHEMA_CHANGED
        )

    def give_up(self, outcome: IngestOutcome = IngestOutcome.RETRY) -> Claim | None:
        held = self.claim
        self.outcome = outcome
        self.claim = None
        self.envelopes = ()
        self.receipt = None
        self.removal = None

        return held


@dataclass(slots=True, eq=False)
class ObjectWork(DeliveryWork):
    event: ObjectEvent
    origin: EventOrigin

    @property
    def is_removal(self) -> bool:
        return self.event.kind is not ObjectEventKind.CREATED

    def provenance(self, contract: TableContract) -> Provenance:
        return Provenance(contract.mode, self.origin, self.event.correlation_id)


@dataclass(slots=True, eq=False)
class ReplayWork(DeliveryWork):
    version: ObjectVersion
    is_unstaged: bool = False

    def replayed_receipt(self, claim: Claim) -> Receipt:
        return replayed_receipt_of(claim, table_of_envelope(claim.pending[0]))

    @property
    def republish_outcome(self) -> RepublishOutcome:
        if self.is_unstaged:
            return RepublishOutcome.NOT_STAGED

        return REPUBLISH_OUTCOME_OF_INGEST.get(
            self.outcome, RepublishOutcome.REPUBLISHED
        )


@dataclass(frozen=True, slots=True)
class CarriedSchemaChange:
    work: DeliveryWork
    table: TableRef
    event_id: str


@dataclass(frozen=True, slots=True)
class LocatedWork:
    work: ObjectWork
    version: ObjectVersion
    located: LocatedObject

    @property
    def contract(self) -> TableContract:
        return self.located.contract

    @property
    def table(self) -> TableRef:
        return table_of(self.contract)

    @property
    def is_checksummed(self) -> bool:
        return self.contract.integrity is IntegrityMode.SHA256

    @property
    def consults_receipt_history(self) -> bool:
        return self.is_checksummed and write_of(self.version) is not None

    @property
    def partition_values(self) -> PartitionValues:
        return self.located.partition.values

    @property
    def write_ordinal(self) -> int:
        claim = self.work.claim

        return 0 if claim is None else claim.write_ordinal

    def fenced(self, last_modified: datetime | None) -> Self:
        return replace(self, version=replace(self.version, last_modified=last_modified))

    def inspected(self, fenced: FencedInspection) -> InspectedWork:
        located = self.fenced(fenced.last_modified)

        return InspectedWork(
            located.work, located.version, located.located, fenced.result
        )

    def receipt(
        self,
        status: ReceiptStatus,
        partition: PartitionRef | None = None,
        fingerprint: str | None = None,
        record_count: RecordCount | None = None,
    ) -> Receipt:
        return Receipt(
            self.version,
            status,
            partition,
            fingerprint,
            record_count,
            self.table,
            sequencer=write_of(self.version),
            last_modified=self.version.last_modified,
            write_ordinal=self.write_ordinal,
        )

    def replayed_receipt(self, claim: Claim) -> Receipt:
        return replayed_receipt_of(claim, self.table)

    def conclude_fate(self, fate: Exception) -> None:
        status = RECEIPT_STATUS_OF_OUTCOME[outcome_of_failure(fate, OBJECT_FATES)]
        self.work.conclude(self.receipt(status))


@dataclass(frozen=True, slots=True)
class InspectedWork(LocatedWork):
    inspection: InspectionResult

    @property
    def registered_object(self) -> RegisteredObject:
        return RegisteredObject(
            self.version, self.inspection.record_count, self.write_ordinal
        )

    def committed(self, catalog_table: CatalogTable) -> CommittedWork:
        return CommittedWork(
            self.work, self.version, self.located, self.inspection, catalog_table
        )

    def committed_receipt(self, partition: PartitionRef | None) -> Receipt:
        return self.receipt(
            ReceiptStatus.COMMITTED,
            partition,
            self.inspection.schema.fingerprint(),
            self.inspection.record_count,
        )


@dataclass(frozen=True, slots=True)
class CommittedWork(InspectedWork):
    catalog_table: CatalogTable
