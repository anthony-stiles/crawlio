from collections.abc import Iterable
from dataclasses import dataclass

from crawlio.application.ingest import DEFAULT_LEASE, IngestService
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.state import Claim, ClaimStatus, Receipt
from crawlio.ports.event_sink import EventSink

from .application_fixtures import Lake
from .ingest_fixtures import (
    CONTRACT,
    OTHER_VALUES,
    VALUES,
    FlakyReceipts,
    ScriptedSink,
    ScriptedState,
    ingest_service,
    inventory_rows,
    probe_claim,
    state_lake,
)

ROWS = inventory_rows(3)


def ids_of(envelopes: Iterable[Envelope]) -> list[str]:
    return sorted(envelope.id for envelope in envelopes)


def stored_version(lake: Lake, key: ObjectKey) -> ObjectVersion:
    (version,) = lake.receipts.receipts_for_object(key).in_flight

    return version


def staged_without_intent(lake: Lake, version: ObjectVersion) -> None:
    claim = lake.receipts.claim(version, DEFAULT_LEASE)
    lake.receipts.stage(claim, claim.pending)
    lake.receipts.release(claim)


@dataclass(frozen=True, slots=True)
class Bench:
    lake: Lake
    state: ScriptedState
    sink: ScriptedSink
    receipts: FlakyReceipts
    contracts: tuple[TableContract, ...]

    @classmethod
    def create(cls, *contracts: TableContract) -> Bench:
        tables = contracts or (CONTRACT,)
        lake, state = state_lake(*tables)

        return cls(lake, state, ScriptedSink(), FlakyReceipts(lake.receipts), tables)

    def put(
        self,
        file_name: str,
        values: tuple[str, ...] = VALUES,
        data: bytes = ROWS,
        contract: TableContract | None = None,
    ) -> ObjectVersion:
        table = self.contracts[0] if contract is None else contract

        return self.lake.put_in_partition(table, values, file_name, data)

    def stage(self, *versions: ObjectVersion) -> tuple[ObjectVersion, ...]:
        down = ScriptedSink()
        down.raising = True
        events = [self.lake.created(version) for version in versions]
        service = ingest_service(self.lake, *self.contracts, sink=down)

        outcomes = service.handle_batch(events)

        assert set(outcomes.values()) == {IngestOutcome.RETRY}
        return tuple(stored_version(self.lake, version.key) for version in versions)

    def staged_pair(self) -> tuple[ObjectVersion, ObjectVersion]:
        first, second = self.stage(
            self.put("a.parquet"), self.put("b.parquet", OTHER_VALUES)
        )

        return first, second

    def ingest_outcomes(self, *versions: ObjectVersion) -> list[IngestOutcome]:
        events = [self.lake.created(version) for version in versions]
        service = ingest_service(
            self.lake, *self.contracts, sink=self.sink, receipts=self.receipts
        )

        outcomes = service.handle_batch(events)

        return [outcomes[event] for event in events]

    def ingest(self, *versions: ObjectVersion) -> None:
        outcomes = self.ingest_outcomes(*versions)

        assert set(outcomes) == {IngestOutcome.REGISTERED}

    def republisher(self, sink: EventSink | None = None) -> IngestService:
        return ingest_service(
            self.lake,
            *self.contracts,
            sink=self.sink if sink is None else sink,
            receipts=self.receipts,
        )

    def probe(self, version: ObjectVersion) -> Claim:
        return probe_claim(self.lake, version)

    def pending(self, version: ObjectVersion) -> tuple[Envelope, ...]:
        return self.probe(version).pending

    def intent(self, version: ObjectVersion) -> Receipt | None:
        return self.probe(version).intended_receipt

    def claim_status(self, version: ObjectVersion) -> ClaimStatus:
        return self.probe(version).status

    def final_receipt(self, version: ObjectVersion) -> Receipt | None:
        return self.probe(version).final_receipt
