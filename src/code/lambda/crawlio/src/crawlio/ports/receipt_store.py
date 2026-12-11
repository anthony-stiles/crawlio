from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Protocol

from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef, WriteEvidence
from crawlio.domain.state import Claim, ObjectReceipts, Receipt, ReceiptStatus


class ReceiptFenced(Exception):
    def __init__(self, version: ObjectVersion) -> None:
        super().__init__(
            f"claim on {version.key.uri} generation {version.generation} "
            f"is no longer held"
        )
        self.version = version


class StagedEnvelopesTooLarge(Exception):
    def __init__(self, version: ObjectVersion) -> None:
        super().__init__(
            f"envelopes staged for {version.key.uri} generation {version.generation} "
            f"are too large for the store"
        )
        self.version = version


class ReceiptStore(Protocol):
    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim: ...

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None: ...

    def complete(self, claim: Claim, receipt: Receipt) -> None: ...

    def release(self, claim: Claim) -> None: ...

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]: ...

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts: ...

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]: ...

    def reopen(self, version: ObjectVersion) -> bool: ...

    def reopen_rewritten(
        self, version: ObjectVersion, evidence: WriteEvidence
    ) -> bool: ...
