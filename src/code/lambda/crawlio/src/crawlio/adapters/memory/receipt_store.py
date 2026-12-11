import secrets
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Lock

from crawlio.domain.events import Envelope
from crawlio.domain.identity import (
    ObjectKey,
    ObjectVersion,
    TableRef,
    WriteEvidence,
)
from crawlio.domain.state import Claim, ObjectReceipts, Receipt, ReceiptStatus
from crawlio.ports.clock import Clock
from crawlio.ports.receipt_store import ReceiptFenced, StagedEnvelopesTooLarge

TOKEN_BYTES = 16

_ReceiptKey = tuple[str, str]


def _receipt_key(version: ObjectVersion) -> _ReceiptKey:
    return (version.key.uri, version.generation)


def _require_positive_limit(limit: int | None) -> None:
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be at least 1, got {limit}")


def _version_rewritten_by(
    version: ObjectVersion, evidence: WriteEvidence
) -> ObjectVersion:
    sequencer = None if evidence.sequencer is None else evidence.sequencer.value

    return replace(version, sequencer=sequencer, last_modified=evidence.last_modified)


@dataclass(frozen=True, slots=True)
class _Lease:
    token: str
    until: datetime
    version: ObjectVersion

    @classmethod
    def starting(
        cls, version: ObjectVersion, now: datetime, duration: timedelta
    ) -> _Lease:
        return cls(secrets.token_hex(TOKEN_BYTES), now + duration, version)

    def is_live_at(self, now: datetime) -> bool:
        return now <= self.until

    def is_held_by(self, claim: Claim) -> bool:
        return self.token == claim.token and self.version == claim.version


@dataclass(frozen=True, slots=True)
class _Completion:
    receipt: Receipt
    at: datetime
    write_ordinal: int

    @property
    def is_quarantined(self) -> bool:
        return self.receipt.status is ReceiptStatus.QUARANTINED

    def is_for(self, table: TableRef, status: ReceiptStatus) -> bool:
        return self.receipt.table == table and self.receipt.status is status

    def is_rewritten_by(self, evidence: WriteEvidence) -> bool:
        return self.receipt.is_rewritten_by(evidence)

    def stamped_receipt(self) -> Receipt:
        return replace(
            self.receipt, completed_at=self.at, write_ordinal=self.write_ordinal
        )


def _completed_at(completion: _Completion) -> datetime:
    return completion.at


@dataclass(slots=True)
class _ReceiptRecord:
    reported_version: ObjectVersion
    lease: _Lease | None = None
    pending: tuple[Envelope, ...] = ()
    intended_receipt: Receipt | None = None
    completion: _Completion | None = None
    reopened_for: TableRef | None = None
    write_ordinal: int = 0
    newest_write: WriteEvidence | None = None

    @property
    def final_receipt(self) -> Receipt | None:
        if self.completion is None:
            return None

        return self.completion.stamped_receipt()

    def complete(self, receipt: Receipt, at: datetime) -> None:
        self._clear_in_flight_work()
        self._raise_newest_write(receipt.evidence)
        self.completion = _Completion(
            self._receipt_showing_newest_write(receipt), at, self.write_ordinal
        )
        self.reopened_for = None

    def reopen(self) -> bool:
        if self.completion is None or not self.completion.is_quarantined:
            return False
        self.reopened_for = self.completion.receipt.table
        self._make_claimable()

        return True

    def reopen_rewritten(self, evidence: WriteEvidence) -> bool:
        if self.completion is None or not self.completion.is_rewritten_by(evidence):
            return False
        self._raise_newest_write(evidence)
        self.write_ordinal += 1
        self.reported_version = _version_rewritten_by(self.reported_version, evidence)
        self._make_claimable()

        return True

    def is_leased_at(self, now: datetime) -> bool:
        return self.lease is not None and self.lease.is_live_at(now)

    def is_held_by(self, claim: Claim) -> bool:
        return self.lease is not None and self.lease.is_held_by(claim)

    def _raise_newest_write(self, seen: WriteEvidence | None) -> None:
        if seen is None:
            return
        if self.newest_write is None:
            self.newest_write = seen
            return
        self.newest_write = self.newest_write.merged_with(seen)

    def _receipt_showing_newest_write(self, receipt: Receipt) -> Receipt:
        if self.newest_write is None:
            return receipt

        return replace(
            receipt,
            sequencer=self.newest_write.sequencer,
            last_modified=self.newest_write.last_modified,
        )

    def _make_claimable(self) -> None:
        self.completion = None
        self._clear_in_flight_work()

    def _clear_in_flight_work(self) -> None:
        self.lease = None
        self.pending = ()
        self.intended_receipt = None


class InMemoryReceiptStore:
    def __init__(self, clock: Clock, max_staged_envelopes: int | None = None) -> None:
        self._clock = clock
        self._max_staged_envelopes = max_staged_envelopes
        self._records: dict[_ReceiptKey, _ReceiptRecord] = {}
        self._lock = Lock()

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        with self._lock:
            record = self._records.setdefault(
                _receipt_key(version), _ReceiptRecord(version)
            )
            final_receipt = record.final_receipt
            if final_receipt is not None:
                return Claim.finalized(version, final_receipt)
            now = self._now()
            if record.is_leased_at(now):
                return Claim.busy(version)
            acquired_lease = _Lease.starting(version, now, lease)
            record.reported_version = version
            record.lease = acquired_lease

            return Claim.acquired(
                version,
                acquired_lease.token,
                record.pending,
                record.intended_receipt,
                record.write_ordinal,
            )

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        with self._lock:
            record = self._held_record(claim)
            self._require_room_for(claim, pending)
            self._require_intent_for_claimed_version(claim, intended_receipt)
            record.pending = tuple(pending)
            record.intended_receipt = intended_receipt

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        with self._lock:
            record = self._held_record(claim)
            self._require_receipt_for_claimed_version(claim, receipt)
            record.complete(receipt, self._now())

    def release(self, claim: Claim) -> None:
        with self._lock:
            self._held_record(claim).lease = None

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]:
        _require_positive_limit(limit)
        with self._lock:
            wanted = [
                completion
                for completion in self._completions()
                if completion.is_for(table, status)
            ]
            newest_first = sorted(wanted, key=_completed_at, reverse=True)

            return iter(
                [completion.stamped_receipt() for completion in newest_first[:limit]]
            )

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts:
        with self._lock:
            records = [
                record
                for record in self._records.values()
                if record.reported_version.key == key
            ]

            return ObjectReceipts(
                final=tuple(
                    record.completion.stamped_receipt()
                    for record in records
                    if record.completion is not None
                ),
                in_flight=tuple(
                    record.reported_version
                    for record in records
                    if record.completion is None
                ),
            )

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        with self._lock:
            reopened = [
                record.reported_version
                for record in self._records.values()
                if record.reopened_for == table
            ]

            return tuple(sorted(reopened, key=_receipt_key))

    def reopen(self, version: ObjectVersion) -> bool:
        with self._lock:
            record = self._records.get(_receipt_key(version))

            return record is not None and record.reopen()

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        with self._lock:
            record = self._records.get(_receipt_key(version))

            return record is not None and record.reopen_rewritten(evidence)

    def _now(self) -> datetime:
        return self._clock.now().astimezone(UTC)

    def _completions(self) -> list[_Completion]:
        return [
            record.completion
            for record in self._records.values()
            if record.completion is not None
        ]

    def _require_room_for(self, claim: Claim, pending: Sequence[Envelope]) -> None:
        if self._max_staged_envelopes is None:
            return
        if len(pending) > self._max_staged_envelopes:
            raise StagedEnvelopesTooLarge(claim.version)

    def _held_record(self, claim: Claim) -> _ReceiptRecord:
        record = self._records.get(_receipt_key(claim.version))
        if record is None or not record.is_held_by(claim):
            raise ReceiptFenced(claim.version)

        return record

    def _require_intent_for_claimed_version(
        self, claim: Claim, intended_receipt: Receipt | None
    ) -> None:
        if intended_receipt is None:
            return
        self._require_receipt_for_claimed_version(claim, intended_receipt)

    @staticmethod
    def _require_receipt_for_claimed_version(claim: Claim, receipt: Receipt) -> None:
        if receipt.version != claim.version:
            raise ReceiptFenced(claim.version)
