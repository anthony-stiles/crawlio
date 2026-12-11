from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_removal import (
    PartitionRemoval,
    Removal,
    RemovalOutcome,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.events import DomainEvent, PartitionEmptyCandidate, PartitionRemoved
from crawlio.domain.identity import ObjectKey, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.clock import Clock

from .application_fixtures import (
    BUCKET,
    CORRELATION_ID,
    DATABASE,
    DEPLOYMENT,
    NOW,
    Lake,
    partition_key,
    table_contract,
)

CONTRACT = table_contract(exclude=("**/*.crc",))
TICK = timedelta(seconds=1)
LATER = timedelta(minutes=10)
INVENTORY_REF = TableRef(DATABASE, "inventory")
VALUES = ("2026", "10", "27", "14")
OTHER_VALUES = ("2026", "10", "27", "15")
DIRECTORY = S3Location(
    BUCKET,
    "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/",
)
PARTITION = PartitionRef(INVENTORY_REF, CONTRACT.layout.names, VALUES)
LIFECYCLE_EXPIRED_REASON = "lifecycle_expired"

IGNORED_UNRESOLVED = Removal(outcome=RemovalOutcome.IGNORED)
IGNORED_LOCATED = Removal(outcome=RemovalOutcome.IGNORED, contract=CONTRACT)
NOT_OWNED_LOCATED = Removal(outcome=RemovalOutcome.NOT_OWNED, contract=CONTRACT)

FOREIGN_OWNERS = [
    pytest.param("other-prod", id="foreign-owner"),
    pytest.param(f"{DEPLOYMENT}-eu", id="owner-extending-the-deployment-name"),
    pytest.param(None, id="missing-owner"),
]
HIDDEN_FILE_NAMES = [
    pytest.param("_SUCCESS", id="success-marker"),
    pytest.param(".tmp/part-9.parquet", id="hidden-directory"),
    pytest.param("part-9.parquet_$folder$", id="folder-marker"),
]
OTHER_NON_DATA_FILE_NAMES = [
    pytest.param("part-9.parquet.crc", id="excluded-by-the-contract"),
    pytest.param("", id="directory-marker"),
    pytest.param("nested/part-9.parquet", id="nested-deeper"),
    pytest.param("arrivalMinute=05/part-9.parquet", id="deeper-partition-level"),
    pytest.param("a/b/part-9.parquet", id="deeply-nested"),
]


def object_key(file_name: str = "part-0.parquet") -> ObjectKey:
    return partition_key(CONTRACT, VALUES, file_name)


def object_event(lake: Lake, kind: ObjectEventKind, key: ObjectKey) -> ObjectEvent:
    return ObjectEvent(kind, key, None, lake.clock.now(), CORRELATION_ID)


def new_removal(
    lake: Lake, *contracts: TableContract, clock: Clock | None = None
) -> PartitionRemoval:
    registry = lake.registry(*contracts)

    return PartitionRemoval(
        registry,
        lake.owned,
        PartitionContents(lake.objects, registry),
        lake.state,
        lake.clock if clock is None else clock,
    )


class TickingClock:
    def __init__(self, start: datetime) -> None:
        self._clock = ManualClock(start)

    def now(self) -> datetime:
        moment = self._clock.now()
        self._clock.advance(TICK)

        return moment


def seed_partition(lake: Lake, owner: str | None = DEPLOYMENT) -> None:
    lake.create_table(CONTRACT, owner=owner)
    lake.add_catalog_partition(CONTRACT, VALUES)


def saved_state(lake: Lake) -> PartitionState | None:
    return lake.state.find_partition(INVENTORY_REF, VALUES)


def registered_state(at: datetime) -> PartitionState:
    return PartitionState.registered(PARTITION, DIRECTORY, at)


def empty_candidate_state(since: datetime, updated_at: datetime) -> PartitionState:
    return PartitionState(
        PARTITION, PartitionStatus.EMPTY_CANDIDATE, DIRECTORY, since, updated_at
    )


def removed_state(at: datetime) -> PartitionState:
    return PartitionState(PARTITION, PartitionStatus.REMOVED, DIRECTORY, None, at)


def quarantined_state(at: datetime) -> PartitionState:
    return PartitionState(PARTITION, PartitionStatus.QUARANTINED, DIRECTORY, None, at)


NON_REMOVED_STATES = [
    pytest.param(registered_state(NOW), id="registered"),
    pytest.param(empty_candidate_state(NOW, NOW), id="empty-candidate"),
    pytest.param(quarantined_state(NOW), id="quarantined"),
]


def empty_candidate_event(since: datetime) -> PartitionEmptyCandidate:
    return PartitionEmptyCandidate(
        PARTITION, DIRECTORY, empty_since=since, occurred_at=since
    )


def partition_removed_event(at: datetime) -> PartitionRemoved:
    return PartitionRemoved(
        PARTITION, DIRECTORY, reason=LIFECYCLE_EXPIRED_REASON, occurred_at=at
    )


def marked_empty_result(since: datetime) -> Removal:
    return Removal(
        outcome=RemovalOutcome.MARKED_EMPTY,
        contract=CONTRACT,
        events=(empty_candidate_event(since),),
    )


@dataclass(frozen=True, slots=True)
class RemovalReport:
    outcome: RemovalOutcome
    contract: TableContract | None
    events: tuple[DomainEvent, ...]
    pending_event: PartitionRemoved | None
    pending_state: PartitionState | None


def report_of(result: Removal) -> RemovalReport:
    pending = result.pending
    if pending is None:
        return RemovalReport(result.outcome, result.contract, result.events, None, None)

    return RemovalReport(
        result.outcome,
        result.contract,
        result.events,
        pending.event,
        pending.removed_state,
    )


def removed_report(at: datetime) -> RemovalReport:
    event = partition_removed_event(at)

    return RemovalReport(
        RemovalOutcome.REMOVED, CONTRACT, (event,), event, removed_state(at)
    )
