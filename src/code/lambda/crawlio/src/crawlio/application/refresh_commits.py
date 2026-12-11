from collections.abc import Callable, Collection
from dataclasses import replace

from crawlio.application.commit_outcome import SchemaCommit
from crawlio.application.held_changes import HeldChanges
from crawlio.application.intent_recovery import InterruptedIntents
from crawlio.application.schema_observation import (
    Observation,
    TableDecider,
    no_change,
    ref_of,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import TableContract
from crawlio.domain.events import SchemaChangeCause
from crawlio.domain.evolution import ChangeKind, EvolutionAction
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeStatus
from crawlio.ports.state_store import StateStore

_MISSING_KINDS = (ChangeKind.COLUMN_MISSING, ChangeKind.FIELD_MISSING)

type CauseCommit = Callable[
    [TableContract, Schema, ObjectVersion, SchemaChangeCause, TableDecider | None],
    SchemaCommit,
]
type Settle = Callable[[Observation], SchemaCommit]


def refreshing(contract: TableContract) -> TableContract:
    policy = contract.evolution
    overrides = {
        **policy.overrides,
        **dict.fromkeys(_MISSING_KINDS, EvolutionAction.IGNORE),
    }
    evolution = replace(policy, overrides=overrides, bootstrap=False)

    return replace(contract, evolution=evolution)


class RefreshCommits:
    def __init__(
        self,
        tables: TableCache,
        state: StateStore,
        intents: InterruptedIntents,
        commit: CauseCommit,
        settle: Settle,
    ) -> None:
        self._tables = tables
        self._state = state
        self._intents = intents
        self._commit = commit
        self._settle = settle

    def refresh(
        self,
        contract: TableContract,
        merged: Schema,
        sample: ObjectVersion,
        decide: TableDecider | None,
    ) -> SchemaCommit:
        self._tables.refresh(ref_of(contract))

        return self._commit(
            refreshing(contract), merged, sample, SchemaChangeCause.REFRESH, decide
        )

    def resume(self, contract: TableContract) -> tuple[SchemaCommit, ...]:
        refreshing_contract = refreshing(contract)
        ref = ref_of(contract)

        return tuple(
            self._finish(refreshing_contract, ref, fingerprint, sample)
            for fingerprint, sample in self._stranded(ref).items()
        )

    def approve(
        self, contract: TableContract, observed_fingerprints: Collection[str]
    ) -> tuple[str, ...]:
        if not observed_fingerprints:
            return ()
        ref = ref_of(contract)
        held = HeldChanges.of(self._tables.refresh(ref), contract)
        approvable = [
            proposal
            for proposal in self._state.changes(ref, ChangeStatus.PROPOSED)
            if proposal.observed_fingerprint in observed_fingerprints
            and held.hold_all(proposal.changes)
        ]
        for proposal in approvable:
            self._state.record_change(proposal.with_status(ChangeStatus.APPROVED))

        return tuple(sorted(proposal.id for proposal in approvable))

    def _stranded(self, ref: TableRef) -> dict[str, ObjectVersion]:
        return {
            change.observed_fingerprint: change.sample_object
            for change in sorted(
                self._intents.applying(ref, SchemaChangeCause.REFRESH),
                key=lambda change: change.created_at,
            )
        }

    def _finish(
        self,
        contract: TableContract,
        ref: TableRef,
        fingerprint: str,
        sample: ObjectVersion,
    ) -> SchemaCommit:
        return self._settle(
            Observation(
                contract,
                ref,
                fingerprint,
                sample,
                SchemaChangeCause.REFRESH,
                no_change,
            )
        )
