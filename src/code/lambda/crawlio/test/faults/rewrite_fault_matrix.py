from dataclasses import dataclass, replace
from itertools import count

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.adapters.memory.object_store import InMemoryObjectStore, sha256_checksum_of
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.events import EventType
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import Claim, ReceiptStatus

from ..application.application_fixtures import (
    ADDITIVE,
    MANUAL,
    STRICT,
    Lake,
    partition_key,
)
from ..application.ingest_fixtures import QUANTITY_FILE, inventory_rows
from ..application.integrity_fixtures import (
    ETAG,
    REGION_VALUES,
    SHA256,
    integrity_contract,
    notified,
)
from ..application.rewrite_fixtures import FILE_NAME, REWRITE_GAP
from .convergence import ConvergenceInputs
from .crash_harness import settle
from .fault_matrix import OBSERVABLE_SCHEMAS

CLAIM = PortCall.RECEIPTS_CLAIM
HEAD = PortCall.OBJECTS_HEAD
OPEN = PortCall.OBJECTS_OPEN
RECEIPTS_FOR_OBJECT = PortCall.RECEIPTS_RECEIPTS_FOR_OBJECT
REOPEN_REWRITTEN = PortCall.RECEIPTS_REOPEN_REWRITTEN
GET_TABLE = PortCall.CATALOG_GET_TABLE
CHANGES = PortCall.STATE_CHANGES
ADD_CHANGE = PortCall.STATE_ADD_CHANGE
GET_PARTITIONS = PortCall.CATALOG_GET_PARTITIONS
FIND_PARTITION = PortCall.STATE_FIND_PARTITION
STAGE = PortCall.RECEIPTS_STAGE
PUBLISH = PortCall.SINK_PUBLISH
COMPLETE = PortCall.RECEIPTS_COMPLETE

FIRST_CONTENT = inventory_rows(3)
OTHER_CONTENT = inventory_rows(5)
FIRST_ORDINAL = 0
REWRITE_ORDINAL = 1


@dataclass(frozen=True, slots=True)
class SchemaVariant:
    name: str
    evolution: EvolutionPolicy
    first: bytes
    first_outcome: IngestOutcome
    first_status: ReceiptStatus
    change_event: EventType | None

    @property
    def records_change(self) -> bool:
        return self.change_event is not None

    @property
    def announces_each_write(self) -> bool:
        return self.first_status is ReceiptStatus.COMMITTED


@dataclass(frozen=True, slots=True)
class RewriteFlow:
    variant: SchemaVariant
    mode: IntegrityMode
    sequenced: bool
    trace: tuple[PortCall, ...]

    @property
    def name(self) -> str:
        evidence = "sequenced" if self.sequenced else "last-modified"

        return f"{self.variant.name}-{self.mode.value}-{evidence}"


class RewriteScene:
    def __init__(self, flow: RewriteFlow) -> None:
        self.contract = integrity_contract(
            "inventory", flow.mode, evolution=flow.variant.evolution
        )
        self.lake = Lake.create()
        self.lake.objects = InMemoryObjectStore(clock=self.lake.clock)
        self.lake.create_table(self.contract)
        self._key = partition_key(self.contract, REGION_VALUES, FILE_NAME)
        self._flow = flow
        self._sequences = count(1)

    def write(self, data: bytes) -> ObjectVersion:
        self.lake.clock.advance(REWRITE_GAP)
        checksum = sha256_checksum_of(data) if self._flow.mode is SHA256 else None
        written = self.lake.objects.put(self._key, data, checksum)
        if not self._flow.sequenced:
            return written

        return replace(written, sequencer=f"{next(self._sequences):016X}")

    def event_of(self, written: ObjectVersion) -> ObjectEvent:
        return self.lake.created(notified(written))


@dataclass(frozen=True, slots=True)
class RewrittenLake:
    flow: RewriteFlow
    lake: Lake
    contract: TableContract
    first: ObjectVersion
    second: ObjectVersion
    events: tuple[ObjectEvent, ...]
    stale: ObjectEvent
    spent_claims: tuple[Claim, ...]

    def inputs(self) -> ConvergenceInputs:
        return ConvergenceInputs(
            (self.contract,), (self.first, self.second), OBSERVABLE_SCHEMAS
        )


def arrange_rewrite(flow: RewriteFlow) -> RewrittenLake:
    scene = RewriteScene(flow)
    first = scene.write(flow.variant.first)
    stale = scene.event_of(first)
    settled_first = settle(scene.lake, scene.contract, [stale], CrashPlan())
    assert settled_first.outcomes == (flow.variant.first_outcome,)
    assert settled_first.attempts == 1
    second = scene.write(OTHER_CONTENT)
    settled_second = settle(
        scene.lake, scene.contract, [scene.event_of(second)], CrashPlan()
    )
    assert settled_second.outcomes == (IngestOutcome.REGISTERED,)
    assert settled_second.attempts == 1
    again = scene.write(flow.variant.first)
    assert again == first
    spent = (*settled_first.stale_claims, *settled_second.stale_claims)

    return RewrittenLake(
        flow,
        scene.lake,
        scene.contract,
        first,
        second,
        (scene.event_of(again),),
        stale,
        spent,
    )


PLAIN = SchemaVariant(
    "plain",
    ADDITIVE,
    FIRST_CONTENT,
    IngestOutcome.REGISTERED,
    ReceiptStatus.COMMITTED,
    change_event=None,
)
PROPOSES = SchemaVariant(
    "proposes",
    MANUAL,
    QUANTITY_FILE,
    IngestOutcome.REGISTERED,
    ReceiptStatus.COMMITTED,
    change_event=EventType.SCHEMA_CHANGE_PROPOSED,
)
QUARANTINES = SchemaVariant(
    "quarantines",
    STRICT,
    QUANTITY_FILE,
    IngestOutcome.QUARANTINED,
    ReceiptStatus.QUARANTINED,
    change_event=EventType.SCHEMA_QUARANTINED,
)

REWRITE_FLOWS = (
    RewriteFlow(
        PLAIN,
        ETAG,
        True,
        (
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PLAIN,
        ETAG,
        False,
        (
            CLAIM,
            HEAD,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PLAIN,
        SHA256,
        True,
        (
            RECEIPTS_FOR_OBJECT,
            HEAD,
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            HEAD,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PLAIN,
        SHA256,
        False,
        (
            HEAD,
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            HEAD,
            GET_TABLE,
            CHANGES,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PROPOSES,
        ETAG,
        True,
        (
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PROPOSES,
        ETAG,
        False,
        (
            CLAIM,
            HEAD,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PROPOSES,
        SHA256,
        True,
        (
            RECEIPTS_FOR_OBJECT,
            HEAD,
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            HEAD,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        PROPOSES,
        SHA256,
        False,
        (
            HEAD,
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            HEAD,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            GET_PARTITIONS,
            FIND_PARTITION,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        QUARANTINES,
        ETAG,
        True,
        (
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        QUARANTINES,
        ETAG,
        False,
        (
            CLAIM,
            HEAD,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        QUARANTINES,
        SHA256,
        True,
        (
            RECEIPTS_FOR_OBJECT,
            HEAD,
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            HEAD,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
    RewriteFlow(
        QUARANTINES,
        SHA256,
        False,
        (
            HEAD,
            CLAIM,
            REOPEN_REWRITTEN,
            CLAIM,
            OPEN,
            HEAD,
            GET_TABLE,
            CHANGES,
            ADD_CHANGE,
            STAGE,
            PUBLISH,
            COMPLETE,
        ),
    ),
)
