import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import SchemaChangeCause
from crawlio.domain.evolution import (
    EvolutionDecision,
    EvolutionOutcome,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus, SnapshotRef

type TableDecider = Callable[[CatalogTable | None], EvolutionDecision]


class StaleAttempt(Exception):
    pass


def change_id(
    ref: TableRef,
    observed_fingerprint: str,
    version_id: str | None,
    cause: SchemaChangeCause = SchemaChangeCause.INGEST,
) -> str:
    identity = [ref.qualified_name, observed_fingerprint, version_id or ""]
    if cause is SchemaChangeCause.REFRESH:
        identity.append(cause.value)
    encoded = json.dumps(identity, separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


def version_of(table: CatalogTable | None) -> str | None:
    return table.version_id if table is not None else None


def ref_of(contract: TableContract) -> TableRef:
    return TableRef(contract.database, contract.name)


def no_change(table: CatalogTable | None) -> EvolutionDecision:
    return EvolutionDecision(
        EvolutionOutcome.UNCHANGED, None if table is None else table.schema
    )


def resolved_for(
    decision: EvolutionDecision, changes: tuple[SchemaChange, ...]
) -> tuple[ResolvedChange, ...]:
    resolved = {item.change: item for item in decision.resolved}

    return tuple(resolved[change] for change in changes)


@dataclass(frozen=True, slots=True)
class Observation:
    contract: TableContract
    ref: TableRef
    fingerprint: str
    sample: ObjectVersion
    cause: SchemaChangeCause
    decide: TableDecider

    def change_id_at(self, version_id: str | None) -> str:
        return change_id(self.ref, self.fingerprint, version_id, self.cause)

    def record(
        self,
        identity: str,
        status: ChangeStatus,
        changes: tuple[ResolvedChange, ...],
        now: datetime,
        previous_snapshot: SnapshotRef | None = None,
        *,
        base_version_id: str | None = None,
        target_fingerprint: str | None = None,
    ) -> ChangeRecord:
        return ChangeRecord(
            identity,
            self.ref,
            status,
            changes,
            self.fingerprint,
            self.sample,
            previous_snapshot,
            now,
            base_version_id,
            target_fingerprint,
        )
