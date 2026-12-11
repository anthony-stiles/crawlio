from collections.abc import Mapping
from dataclasses import dataclass
from itertools import batched

from crawlio.application.ingest import IngestOutcome, IngestService
from crawlio.domain.events import EventOrigin
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.state import ReceiptStatus
from crawlio.ports.clock import Clock
from crawlio.ports.receipt_store import ReceiptStore

READMIT_BATCH_SIZE = 100


@dataclass(frozen=True, slots=True)
class _Planned:
    quarantined: tuple[ObjectVersion, ...]
    reopened: tuple[ObjectVersion, ...]

    @property
    def versions(self) -> tuple[ObjectVersion, ...]:
        return tuple(dict.fromkeys((*self.quarantined, *self.reopened)))

    def needs_reopening(self, version: ObjectVersion) -> bool:
        return version not in self.reopened


class Readmission:
    def __init__(
        self,
        receipts: ReceiptStore,
        ingest: IngestService,
        clock: Clock,
        batch_size: int = READMIT_BATCH_SIZE,
    ) -> None:
        self._receipts = receipts
        self._ingest = ingest
        self._clock = clock
        self._batch_size = batch_size

    def plan(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        return self._planned(table).versions

    def readmit(
        self, table: TableRef, correlation_id: str
    ) -> Mapping[ObjectVersion, IngestOutcome]:
        return self._ingest_planned(self._planned(table), correlation_id)

    def resume(
        self, table: TableRef, correlation_id: str
    ) -> Mapping[ObjectVersion, IngestOutcome]:
        reopened = _Planned((), self._receipts.reopened_for_table(table))

        return self._ingest_planned(reopened, correlation_id)

    def _ingest_planned(
        self, planned: _Planned, correlation_id: str
    ) -> Mapping[ObjectVersion, IngestOutcome]:
        outcomes: dict[ObjectVersion, IngestOutcome] = {}
        for batch in batched(planned.versions, self._batch_size, strict=False):
            outcomes |= self._readmit_batch(planned, batch, correlation_id)

        return outcomes

    def _planned(self, table: TableRef) -> _Planned:
        quarantined = self._receipts.receipts_for_table(
            table, ReceiptStatus.QUARANTINED
        )

        return _Planned(
            tuple(receipt.version for receipt in quarantined),
            self._receipts.reopened_for_table(table),
        )

    def _readmit_batch(
        self,
        planned: _Planned,
        batch: tuple[ObjectVersion, ...],
        correlation_id: str,
    ) -> Mapping[ObjectVersion, IngestOutcome]:
        events = {
            version: self._created_event(version, correlation_id)
            for version in batch
            if not planned.needs_reopening(version) or self._receipts.reopen(version)
        }
        if not events:
            return {}
        handled = self._ingest.handle_batch(
            list(events.values()), origin=EventOrigin.OPERATOR
        )

        return {version: handled[event] for version, event in events.items()}

    def _created_event(
        self, version: ObjectVersion, correlation_id: str
    ) -> ObjectEvent:
        return ObjectEvent(
            ObjectEventKind.CREATED,
            version.key,
            version,
            self._clock.now(),
            correlation_id,
        )
