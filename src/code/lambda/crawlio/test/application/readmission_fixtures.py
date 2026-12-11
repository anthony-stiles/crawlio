from collections.abc import Sequence
from datetime import timedelta

import pytest
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.readmission import Readmission
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import Claim, ReceiptStatus
from crawlio.ports.clock import Clock
from crawlio.ports.event_sink import EventSink, PublishResult

from .application_fixtures import STRICT, table_contract
from .ingest_fixtures import ScriptedSink, ingest_service
from .refresh_fixtures import INVENTORY_FILE, READMIT_CORRELATION_ID, RefreshScene

LEASE_EXPIRED = DEFAULT_LEASE + timedelta(seconds=1)


class ProcessDied(BaseException):
    pass


class WatchedReceipts(InMemoryReceiptStore):
    def __init__(self, clock: Clock) -> None:
        super().__init__(clock)
        self.is_dying_on_claim = False
        self.reopened: list[ObjectVersion] = []
        self.claimed: list[ObjectVersion] = []

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        if self.is_dying_on_claim:
            raise ProcessDied
        self.claimed.append(version)

        return super().claim(version, lease)

    def reopen(self, version: ObjectVersion) -> bool:
        self.reopened.append(version)

        return super().reopen(version)


class SinkThatDiesOnce:
    def __init__(self) -> None:
        self.seen: list[Envelope] = []
        self.accepted: list[Envelope] = []
        self._has_died = False

    @property
    def name(self) -> str:
        return "dies-once"

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self.seen.extend(envelopes)
        if not self._has_died:
            self._has_died = True
            raise ProcessDied
        self.accepted.extend(envelopes)

        return PublishResult()


class ReadmissionScene:
    def __init__(self, sink: ScriptedSink | None = None) -> None:
        self.table_scene = RefreshScene(table_contract(evolution=STRICT))
        self.receipts = WatchedReceipts(self.table_scene.lake.clock)
        self.table_scene.lake.receipts = self.receipts
        self.sink = ScriptedSink() if sink is None else sink
        self.readmission = self.readmission_to(self.sink)

    @property
    def ref(self) -> TableRef:
        return self.table_scene.ref

    def readmission_to(self, sink: EventSink, batch_size: int = 100) -> Readmission:
        service = ingest_service(
            self.table_scene.lake,
            self.table_scene.contract,
            sink=sink,
            receipts=self.receipts,
        )

        return Readmission(
            receipts=self.receipts,
            ingest=service,
            clock=self.table_scene.lake.clock,
            batch_size=batch_size,
        )

    def quarantined(
        self,
        file_name: str,
        data: bytes = INVENTORY_FILE,
        table: TableRef | None = None,
    ) -> ObjectVersion:
        version = self.table_scene.put(file_name, data)
        self.table_scene.seed_receipt(version, ReceiptStatus.QUARANTINED, table)

        return version

    def stranded_by_a_crash_after_reopen(self, *file_names: str) -> list[ObjectVersion]:
        versions = [self.quarantined(file_name) for file_name in file_names]
        self.receipts.is_dying_on_claim = True
        with pytest.raises(ProcessDied):
            self.readmission.readmit(self.ref, READMIT_CORRELATION_ID)
        self.receipts.is_dying_on_claim = False

        return versions

    def expire_leases(self) -> None:
        self.table_scene.lake.clock.advance(LEASE_EXPIRED)

    def still_quarantined(self) -> list[ObjectVersion]:
        return self.versions_with(ReceiptStatus.QUARANTINED)

    def versions_with(self, status: ReceiptStatus) -> list[ObjectVersion]:
        return [
            receipt.version
            for receipt in self.receipts.receipts_for_table(self.ref, status)
        ]


def published_of(sink: ScriptedSink, event_type: EventType) -> list[Envelope]:
    return [envelope for envelope in sink.accepted if envelope.type is event_type]


def attempted_ids_of(sink: ScriptedSink, event_type: EventType) -> list[str]:
    return [
        envelope.id
        for attempt in sink.attempts
        for envelope in attempt
        if envelope.type is event_type
    ]
