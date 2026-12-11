from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import chain

from crawlio.application.event_delivery import EventDelivery, Provenance
from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.application.object_lookup import ObjectLookup
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.refresh_selection import (
    APPROVED_KINDS,
    FileEvidence,
    MergedEvidence,
    MergeSelector,
    Reading,
    RefreshedFile,
    RefreshFileOutcome,
)
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.config.registry import ContractRegistry, LocatedObject, ObjectResolution
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventOrigin, RejectionReason, SchemaChanged
from crawlio.domain.evolution import (
    EvolutionAction,
    EvolutionDecision,
    EvolutionOutcome,
    EvolutionPolicy,
    ResolvedChange,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import Receipt, ReceiptStatus
from crawlio.formats.inspection import InspectionError
from crawlio.ports.byte_source import ObjectGenerationChanged, ObjectRemoved
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.receipt_store import ReceiptStore

__all__ = [
    "RefreshError",
    "RefreshFileOutcome",
    "RefreshFrom",
    "RefreshLatest",
    "RefreshPlan",
    "RefreshResult",
    "RefreshSource",
    "RefreshedFile",
    "SchemaRefresh",
]

_READMITTING_DECISIONS = (CommitDecision.EVOLVED, CommitDecision.UNCHANGED)
_REFRESHABLE_RECEIPT_STATUSES = (ReceiptStatus.COMMITTED, ReceiptStatus.QUARANTINED)
_READ_FAILURES = (InspectionError, ObjectRemoved, ObjectGenerationChanged)
_ABSENT_ETAG = "absent"
_UNKNOWN_COMPLETION = datetime.min.replace(tzinfo=UTC)


class RefreshError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RefreshFrom:
    keys: tuple[ObjectKey, ...]

    def __post_init__(self) -> None:
        if not self.keys:
            raise RefreshError("refreshing from files needs at least one object key")


@dataclass(frozen=True, slots=True)
class RefreshLatest:
    count: int

    def __post_init__(self) -> None:
        if self.count < 1:
            raise RefreshError(
                f"refreshing from receipts needs a count of 1 or more, got {self.count}"
            )


type RefreshSource = RefreshFrom | RefreshLatest


@dataclass(frozen=True, slots=True)
class RefreshPlan:
    table: CatalogTable
    files: tuple[RefreshedFile, ...]
    target: Schema

    @property
    def changes_schema(self) -> bool:
        return self.target != self.table.schema

    def lines(self) -> tuple[str, ...]:
        columns = ", ".join(
            f"{column.name} {column.type.render()}" for column in self.target.columns
        )

        return (
            f"table: {self.table.ref.qualified_name}",
            *chain.from_iterable(file.lines() for file in self.files),
            f"target: {columns}",
        )


@dataclass(frozen=True, slots=True)
class RefreshResult:
    plan: RefreshPlan
    decision: CommitDecision
    approved: tuple[str, ...]

    @property
    def readmits(self) -> bool:
        return self.decision in _READMITTING_DECISIONS

    def lines(self) -> tuple[str, ...]:
        return (
            f"decision: {self.decision.value}",
            *self.plan.lines(),
            *(f"approved: {change_id}" for change_id in self.approved),
        )


def _table_ref_of(contract: TableContract) -> TableRef:
    return TableRef(contract.database, contract.name)


def _approving(contract: TableContract) -> TableContract:
    policy = contract.evolution
    overrides = {
        **policy.overrides,
        **dict.fromkeys(APPROVED_KINDS, EvolutionAction.APPLY),
    }
    approving = EvolutionPolicy(
        overrides=overrides,
        bootstrap=False,
        preset=policy.preset,
        readers=policy.readers,
    )

    return replace(contract, evolution=approving)


def _unreadable(version: ObjectVersion, reason: str) -> RefreshedFile:
    return RefreshedFile(version, RefreshFileOutcome.UNREADABLE, reason=reason)


def _placement_of(resolution: ObjectResolution) -> str:
    if isinstance(resolution, LocatedObject):
        return f"belongs to {_table_ref_of(resolution.contract).qualified_name}"

    return f"is {resolution.kind.value}"


def _completion_of(receipt: Receipt) -> datetime:
    return receipt.completed_at or _UNKNOWN_COMPLETION


@dataclass(frozen=True, slots=True)
class _Target:
    contract: TableContract
    approving: TableContract
    table: CatalogTable


@dataclass(frozen=True, slots=True)
class _Candidate:
    version: ObjectVersion
    is_present: bool = True

    @classmethod
    def absent(cls, key: ObjectKey) -> _Candidate:
        return cls(ObjectVersion(key, 0, _ABSENT_ETAG), is_present=False)


class _Selection:
    def __init__(
        self, registry: ContractRegistry, lookup: ObjectLookup, receipts: ReceiptStore
    ) -> None:
        self._registry = registry
        self._lookup = lookup
        self._receipts = receipts

    def candidates(
        self, target: _Target, source: RefreshSource
    ) -> tuple[_Candidate, ...]:
        if isinstance(source, RefreshFrom):
            return tuple(self._named(target, key) for key in source.keys)

        return self._latest(target, source.count)

    def _named(self, target: _Target, key: ObjectKey) -> _Candidate:
        located = self._located(target, key)
        found = self._lookup.find(key, located)
        if found is None:
            return _Candidate.absent(key)

        return _Candidate(found)

    def _located(self, target: _Target, key: ObjectKey) -> LocatedObject:
        resolution = self._registry.resolve(key.bucket, key.key)
        ref = target.table.ref
        if (
            isinstance(resolution, LocatedObject)
            and _table_ref_of(resolution.contract) == ref
        ):
            return resolution

        raise RefreshError(
            f"{key.uri} cannot be refreshed into {ref.qualified_name}: "
            f"it {_placement_of(resolution)}"
        )

    def _latest(self, target: _Target, count: int) -> tuple[_Candidate, ...]:
        newest_first = sorted(
            self._receipts_of(target.table.ref, count),
            key=_completion_of,
            reverse=True,
        )

        return tuple(
            _Candidate(receipt.version) for receipt in reversed(newest_first[:count])
        )

    def _receipts_of(self, ref: TableRef, count: int) -> Iterator[Receipt]:
        return chain.from_iterable(
            self._receipts.receipts_for_table(ref, status, limit=count)
            for status in _REFRESHABLE_RECEIPT_STATUSES
        )


class _FileReader:
    def __init__(self, integrity: ObjectIntegrity) -> None:
        self._integrity = integrity
        self._decider = EvolutionDecider()

    def read(self, contract: TableContract, candidate: _Candidate) -> Reading:
        version = candidate.version
        if not candidate.is_present:
            return _unreadable(
                version, f"{version.key.uri} was not found in the object store"
            )
        try:
            return self._evidence_of(contract, version)
        except _READ_FAILURES as error:
            return _unreadable(version, str(error))

    def _evidence_of(self, contract: TableContract, version: ObjectVersion) -> Reading:
        identified = self._integrity.identify(contract, version)
        if self._integrity.lacks_checksum(contract, identified):
            return _unreadable(identified, RejectionReason.CHECKSUM_MISSING.value)
        inspection = self._integrity.inspect(contract, identified)

        return FileEvidence(
            identified, self._decider.project(contract, inspection.schema)
        )


def _sample_of(table: TableRef, files: tuple[RefreshedFile, ...]) -> ObjectVersion:
    merging = [file for file in files if file.merges]
    if not merging:
        raise RefreshError(f"no file can be merged into {table.qualified_name}")
    merged = next(
        (file for file in merging if file.outcome is RefreshFileOutcome.MERGED),
        merging[0],
    )

    return merged.version


def _schema_changed_ids(commit: SchemaCommit) -> tuple[str, ...]:
    return tuple(
        event.event_id for event in commit.events if isinstance(event, SchemaChanged)
    )


@dataclass(frozen=True, slots=True)
class _Folded:
    plan: RefreshPlan
    evidence: MergedEvidence

    @property
    def merges(self) -> bool:
        return any(file.merges for file in self.plan.files)

    def quarantining(self) -> EvolutionDecision:
        blocking = self._resolved_where(RefreshFileOutcome.BLOCKED)

        return EvolutionDecision(
            EvolutionOutcome.QUARANTINE,
            None,
            blocking=tuple(resolved.change for resolved in blocking),
            resolved=blocking,
        )

    def proposing(self, decision: EvolutionDecision) -> EvolutionDecision:
        if decision.outcome is not EvolutionOutcome.EVOLVE:
            return decision
        proposals = tuple(
            resolved
            for resolved in self._resolved_where(
                RefreshFileOutcome.MERGED, RefreshFileOutcome.UNCHANGED
            )
            if resolved.effective is EvolutionAction.PROPOSE
        )

        return replace(
            decision,
            proposed=(*decision.proposed, *(proposal.change for proposal in proposals)),
            resolved=(*decision.resolved, *proposals),
        )

    def _resolved_where(
        self, *outcomes: RefreshFileOutcome
    ) -> tuple[ResolvedChange, ...]:
        return tuple(
            dict.fromkeys(
                resolved
                for file in self.plan.files
                if file.outcome in outcomes
                for resolved in file.changes
            )
        )


@dataclass(frozen=True, slots=True)
class _Readings:
    items: tuple[Reading, ...]

    def folded_over(self, contract: TableContract, table: CatalogTable) -> _Folded:
        evidences = tuple(item for item in self.items if isinstance(item, FileEvidence))
        selected = MergeSelector(contract, table, evidences).select()
        files = self._interleaved(selected.files)

        return _Folded(RefreshPlan(table, files, selected.target), selected.evidence)

    def _interleaved(
        self, judged: tuple[RefreshedFile, ...]
    ) -> tuple[RefreshedFile, ...]:
        pending = iter(judged)

        return tuple(
            next(pending) if isinstance(item, FileEvidence) else item
            for item in self.items
        )


class _Refold:
    def __init__(
        self, contract: TableContract, readings: _Readings, planned: _Folded
    ) -> None:
        self._contract = contract
        self._readings = readings
        self._decider = EvolutionDecider()
        self.landed = planned

    def decide(self, table: CatalogTable | None) -> EvolutionDecision:
        if table is None:
            return self._decider.decide(
                self._contract, None, self.landed.evidence.schema
            )
        self.landed = self._readings.folded_over(self._contract, table)
        if not self.landed.merges:
            return self.landed.quarantining()
        decision = self._decider.decide(self._contract, table, self.landed.plan.target)

        return self.landed.proposing(decision)


def _decision_of(
    commit: SchemaCommit, resumed: tuple[SchemaCommit, ...]
) -> CommitDecision:
    return next(
        (
            settled.decision
            for settled in (commit, *resumed)
            if settled.decision is not CommitDecision.UNCHANGED
        ),
        CommitDecision.UNCHANGED,
    )


class SchemaRefresh:
    def __init__(
        self,
        registry: ContractRegistry,
        catalog: OwnedCatalog,
        objects: ObjectStore,
        receipts: ReceiptStore,
        integrity: ObjectIntegrity,
        committer: SchemaCommitter,
        delivery: EventDelivery,
    ) -> None:
        self._registry = registry
        self._catalog = catalog
        self._committer = committer
        self._delivery = delivery
        self._selection = _Selection(registry, ObjectLookup(objects), receipts)
        self._reader = _FileReader(integrity)

    def plan(self, table: TableRef, source: RefreshSource) -> RefreshPlan:
        target = self._target_of(table)
        readings = self._readings(target, source)

        return readings.folded_over(target.approving, target.table).plan

    def apply(
        self, table: TableRef, source: RefreshSource, correlation_id: str
    ) -> RefreshResult:
        target = self._target_of(table)
        resumed = self._finish_stranded(target, correlation_id)
        readings = self._readings(target, source)

        return self._committed(
            self._target_of(table), readings, resumed, correlation_id
        )

    def _committed(
        self,
        target: _Target,
        readings: _Readings,
        resumed: tuple[SchemaCommit, ...],
        correlation_id: str,
    ) -> RefreshResult:
        planned = readings.folded_over(target.approving, target.table)
        sample = _sample_of(target.table.ref, planned.plan.files)
        refold = _Refold(target.approving, readings, planned)
        commit = self._committer.refresh(
            target.approving, planned.evidence.schema, sample, refold.decide
        )
        self._deliver(target.contract, commit, correlation_id)

        return RefreshResult(
            refold.landed.plan,
            _decision_of(commit, resumed),
            self._approved(target.contract, refold.landed.evidence, commit),
        )

    def _target_of(self, ref: TableRef) -> _Target:
        contract = self._registry.contract(ref.database, ref.name)
        if contract is None:
            raise RefreshError(f"{ref.qualified_name} is not in the configuration")
        table = self._catalog.get_table(ref)
        if table is None:
            raise RefreshError(f"{ref.qualified_name} does not exist in the catalog")
        if not table.is_owned_by(contract.deployment):
            raise RefreshError(
                f"{ref.qualified_name} is not owned by {contract.deployment}"
            )

        return _Target(contract, _approving(contract), table)

    def _finish_stranded(
        self, target: _Target, correlation_id: str
    ) -> tuple[SchemaCommit, ...]:
        resumed = self._committer.resume_refreshes(target.approving)
        for commit in resumed:
            self._deliver(target.contract, commit, correlation_id)

        return resumed

    def _readings(self, target: _Target, source: RefreshSource) -> _Readings:
        return _Readings(
            tuple(
                self._reader.read(target.approving, candidate)
                for candidate in self._selection.candidates(target, source)
            )
        )

    def _deliver(
        self, contract: TableContract, commit: SchemaCommit, correlation_id: str
    ) -> None:
        provenance = Provenance(contract.mode, EventOrigin.OPERATOR, correlation_id)
        self._delivery.deliver(commit.events, provenance)
        self._committer.confirm_delivered(
            _table_ref_of(contract), _schema_changed_ids(commit)
        )

    def _approved(
        self, contract: TableContract, evidence: MergedEvidence, commit: SchemaCommit
    ) -> tuple[str, ...]:
        if commit.table is None or commit.decision not in _READMITTING_DECISIONS:
            return ()

        return self._committer.approve_proposals(
            contract, evidence.settled_by(commit.table)
        )
