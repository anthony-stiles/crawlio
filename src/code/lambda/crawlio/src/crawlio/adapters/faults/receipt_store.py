from collections.abc import Iterator, Sequence
from datetime import timedelta

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef, WriteEvidence
from crawlio.domain.state import Claim, ObjectReceipts, Receipt, ReceiptStatus
from crawlio.ports.receipt_store import ReceiptStore


class FaultInjectingReceiptStore:
    def __init__(self, inner: ReceiptStore, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        return self._plan.run(
            PortCall.RECEIPTS_CLAIM, lambda: self._inner.claim(version, lease)
        )

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        self._plan.run(
            PortCall.RECEIPTS_STAGE,
            lambda: self._inner.stage(claim, pending, intended_receipt),
        )

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        self._plan.run(
            PortCall.RECEIPTS_COMPLETE, lambda: self._inner.complete(claim, receipt)
        )

    def release(self, claim: Claim) -> None:
        self._plan.run(PortCall.RECEIPTS_RELEASE, lambda: self._inner.release(claim))

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]:
        return self._plan.run(
            PortCall.RECEIPTS_RECEIPTS_FOR_TABLE,
            lambda: self._inner.receipts_for_table(table, status, limit),
        )

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts:
        return self._plan.run(
            PortCall.RECEIPTS_RECEIPTS_FOR_OBJECT,
            lambda: self._inner.receipts_for_object(key),
        )

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        return self._plan.run(
            PortCall.RECEIPTS_REOPENED_FOR_TABLE,
            lambda: self._inner.reopened_for_table(table),
        )

    def reopen(self, version: ObjectVersion) -> bool:
        return self._plan.run(
            PortCall.RECEIPTS_REOPEN, lambda: self._inner.reopen(version)
        )

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        return self._plan.run(
            PortCall.RECEIPTS_REOPEN_REWRITTEN,
            lambda: self._inner.reopen_rewritten(version, evidence),
        )
