from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import chain

from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionDecision,
    EvolutionOutcome,
    ResolvedChange,
    SchemaMerger,
)
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.schema import Schema

__all__ = [
    "APPROVED_KINDS",
    "FileEvidence",
    "MergeSelector",
    "MergedEvidence",
    "Reading",
    "RefreshFileOutcome",
    "RefreshedFile",
    "SelectedFiles",
]

APPROVED_KINDS = (
    ChangeKind.COLUMN_ADDED,
    ChangeKind.FIELD_ADDED,
    ChangeKind.TYPE_WIDENED,
)


class RefreshFileOutcome(StrEnum):
    MERGED = "merged"
    UNCHANGED = "unchanged"
    BLOCKED = "blocked"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class RefreshedFile:
    version: ObjectVersion
    outcome: RefreshFileOutcome
    observed_fingerprint: str | None = None
    changes: tuple[ResolvedChange, ...] = ()
    reason: str | None = None

    @property
    def merges(self) -> bool:
        return self.outcome in (RefreshFileOutcome.MERGED, RefreshFileOutcome.UNCHANGED)

    @property
    def approves(self) -> bool:
        return self.merges and all(
            change.effective is not EvolutionAction.PROPOSE for change in self.changes
        )

    def lines(self) -> tuple[str, ...]:
        header = f"{self.version.key.uri}: {self.outcome.value}"
        if self.reason is not None:
            return (header, f"  reason: {self.reason}")

        return (
            header,
            *(
                f"  {change.effective.value}: {change.change.describe()}"
                for change in self.changes
            ),
        )


@dataclass(frozen=True, slots=True)
class FileEvidence:
    version: ObjectVersion
    schema: Schema

    @property
    def fingerprint(self) -> str:
        return self.schema.fingerprint()


type Reading = FileEvidence | RefreshedFile


def _resolved_as(
    decision: EvolutionDecision, action: EvolutionAction
) -> tuple[ResolvedChange, ...]:
    return tuple(
        resolved for resolved in decision.resolved if resolved.effective is action
    )


def _describing(changes: tuple[ResolvedChange, ...]) -> str:
    return "; ".join(resolved.change.describe() for resolved in changes)


def _refreshed(
    evidence: FileEvidence,
    outcome: RefreshFileOutcome,
    changes: tuple[ResolvedChange, ...],
    reason: str | None = None,
) -> RefreshedFile:
    return RefreshedFile(
        evidence.version, outcome, evidence.fingerprint, changes, reason
    )


class MergedEvidence:
    def __init__(self, contract: TableContract) -> None:
        self._contract = contract
        self._decider = EvolutionDecider()
        self._merger = SchemaMerger()
        self._schemas: dict[str, Schema] = {}
        self.schema = Schema(())

    def add(self, projected: Schema) -> None:
        self._schemas[projected.fingerprint()] = projected
        typed = projected.typed()
        changes = self._contract.comparator().compare(self.schema, typed).changes
        additive = tuple(change for change in changes if change.kind in APPROVED_KINDS)
        self.schema = self._merger.merge(self.schema, typed, additive)

    def settled_by(self, committed: CatalogTable) -> frozenset[str]:
        return frozenset(
            fingerprint
            for fingerprint, projected in self._schemas.items()
            if self._is_settled(committed, projected)
        )

    def _is_settled(self, committed: CatalogTable, projected: Schema) -> bool:
        decision = self._decider.decide(self._contract, committed, projected)

        return decision.outcome is EvolutionOutcome.UNCHANGED and not decision.proposed


class SchemaFold:
    def __init__(self, contract: TableContract, table: CatalogTable) -> None:
        self._contract = contract
        self._table = table
        self._decider = EvolutionDecider()
        self._merger = SchemaMerger()
        self.target = table.schema
        self.evidence = MergedEvidence(contract)

    def judge(self, evidences: Sequence[FileEvidence]) -> tuple[RefreshedFile, ...]:
        added = tuple(self.add(evidence) for evidence in evidences)
        final = replace(self._table, schema=self.target)

        return tuple(
            self._rechecked(evidence, file, final)
            for evidence, file in zip(evidences, added, strict=True)
        )

    def add(self, evidence: FileEvidence) -> RefreshedFile:
        running = replace(self._table, schema=self.target)
        decision = self._decider.decide(self._contract, running, evidence.schema)
        refreshed = self._judged(evidence, decision)
        if refreshed.merges:
            self.evidence.add(evidence.schema)

        return refreshed

    def _rechecked(
        self, evidence: FileEvidence, file: RefreshedFile, final: CatalogTable
    ) -> RefreshedFile:
        if not file.merges:
            return file
        decision = self._decider.decide(self._contract, final, evidence.schema)
        if decision.outcome is not EvolutionOutcome.QUARANTINE:
            return file

        return self._blocked(evidence, decision)

    def _judged(
        self, evidence: FileEvidence, decision: EvolutionDecision
    ) -> RefreshedFile:
        match decision:
            case EvolutionDecision(outcome=EvolutionOutcome.QUARANTINE):
                self.target = self._with_applicable(evidence, decision)

                return self._blocked(evidence, decision)
            case EvolutionDecision(
                outcome=EvolutionOutcome.EVOLVE, target=Schema() as target
            ):
                self.target = target

                return _refreshed(
                    evidence, RefreshFileOutcome.MERGED, decision.resolved
                )
            case _:
                proposals = _resolved_as(decision, EvolutionAction.PROPOSE)

                return _refreshed(evidence, RefreshFileOutcome.UNCHANGED, proposals)

    def _with_applicable(
        self, evidence: FileEvidence, decision: EvolutionDecision
    ) -> Schema:
        applicable = tuple(
            resolved.change
            for resolved in _resolved_as(decision, EvolutionAction.APPLY)
        )

        return self._merger.merge(self.target, evidence.schema, applicable)

    @staticmethod
    def _blocked(evidence: FileEvidence, decision: EvolutionDecision) -> RefreshedFile:
        blocking = _resolved_as(decision, EvolutionAction.QUARANTINE)

        return _refreshed(
            evidence, RefreshFileOutcome.BLOCKED, blocking, _describing(blocking)
        )


@dataclass(frozen=True, slots=True)
class SelectedFiles:
    files: tuple[RefreshedFile, ...]
    target: Schema
    evidence: MergedEvidence


@dataclass(frozen=True, slots=True)
class _Judged:
    positions: tuple[int, ...]
    files: tuple[RefreshedFile, ...]
    target: Schema
    evidence: MergedEvidence

    @property
    def blocked(self) -> frozenset[int]:
        return frozenset(
            position
            for position, file in zip(self.positions, self.files, strict=True)
            if not file.merges
        )

    @property
    def is_coherent(self) -> bool:
        return not self.blocked

    @property
    def by_position(self) -> dict[int, RefreshedFile]:
        return dict(zip(self.positions, self.files, strict=True))


class MergeSelector:
    def __init__(
        self,
        contract: TableContract,
        table: CatalogTable,
        evidences: tuple[FileEvidence, ...],
    ) -> None:
        self._contract = contract
        self._table = table
        self._evidences = evidences

    def select(self) -> SelectedFiles:
        chosen = self._readmitted(self._unblocked())
        judged = self._judge(chosen)

        return SelectedFiles(
            self._files_of(chosen, judged), judged.target, judged.evidence
        )

    def _unblocked(self) -> frozenset[int]:
        kept = frozenset(range(len(self._evidences)))
        judged = self._judge(kept)
        while not judged.is_coherent:
            kept -= judged.blocked
            judged = self._judge(kept)

        return kept

    def _readmitted(self, unblocked: frozenset[int]) -> frozenset[int]:
        chosen = unblocked
        while True:
            grown = self._walked(chosen)
            if grown == chosen:
                return chosen
            chosen = grown

    def _walked(self, chosen: frozenset[int]) -> frozenset[int]:
        grown = chosen
        for position in range(len(self._evidences)):
            if position not in chosen and self._is_coherent(grown | {position}):
                grown |= {position}

        return grown

    def _is_coherent(self, positions: frozenset[int]) -> bool:
        return self._judge(positions).is_coherent

    def _judge(self, positions: frozenset[int]) -> _Judged:
        ordered = tuple(sorted(positions))
        fold = SchemaFold(self._contract, self._table)
        files = fold.judge(tuple(self._evidences[position] for position in ordered))

        return _Judged(ordered, files, fold.target, fold.evidence)

    def _files_of(
        self, chosen: frozenset[int], judged: _Judged
    ) -> tuple[RefreshedFile, ...]:
        judged_files = judged.by_position

        return tuple(
            judged_files[position]
            if position in chosen
            else self._excluded(position, chosen, judged.target)
            for position in range(len(self._evidences))
        )

    def _excluded(
        self, position: int, chosen: frozenset[int], target: Schema
    ) -> RefreshedFile:
        final = replace(self._table, schema=target)
        alone = SchemaFold(self._contract, final).add(self._evidences[position])
        if alone.outcome is RefreshFileOutcome.BLOCKED:
            return alone

        return self._breaking(position, chosen)

    def _breaking(self, position: int, chosen: frozenset[int]) -> RefreshedFile:
        evidence = self._evidences[position]
        judged = self._judge(chosen | {position})
        broken = tuple(
            file for file in judged.files if file.outcome is RefreshFileOutcome.BLOCKED
        )
        reasons = (
            f"would make {file.version.key.uri} unreadable: {_describing(file.changes)}"
            for file in broken
        )

        return _refreshed(
            evidence,
            RefreshFileOutcome.BLOCKED,
            tuple(chain.from_iterable(file.changes for file in broken)),
            "; ".join(reasons),
        )
