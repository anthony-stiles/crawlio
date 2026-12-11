from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime

from crawlio.application.change_snapshots import (
    INLINE_SNAPSHOT_LIMIT_BYTES,
    SnapshotPreserver,
)
from crawlio.application.commit_outcome import CommitDecision, SchemaCommit
from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.application.intent_recovery import (
    InterruptedIntents,
    evolution_schema_changed,
    is_outrun,
)
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.refresh_commits import RefreshCommits
from crawlio.application.schema_observation import (
    Observation,
    StaleAttempt,
    TableDecider,
    change_id,
    ref_of,
    resolved_for,
    version_of,
)
from crawlio.application.table_cache import TableCache
from crawlio.application.write_ahead import WriteAheadIntents
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import (
    SchemaChangeCause,
    SchemaChanged,
    SchemaChangeProposed,
    SchemaQuarantined,
)
from crawlio.domain.evolution import EvolutionDecision, EvolutionOutcome
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.ports.archive import Archive
from crawlio.ports.catalog import CatalogConflict, NotOwned
from crawlio.ports.clock import Clock
from crawlio.ports.state_store import StateStore

__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "CommitDecision",
    "SchemaCommit",
    "SchemaCommitter",
    "TableDecider",
    "change_id",
]

DEFAULT_MAX_ATTEMPTS = 3

_UNMEMOISED_DECISIONS = frozenset(
    {CommitDecision.CONFLICTED, CommitDecision.TABLE_MISSING}
)


def _schema_changed_event_id(record: ChangeRecord) -> str:
    fingerprint = record.observed_fingerprint
    event = evolution_schema_changed(
        record, fingerprint, fingerprint, record.created_at, SchemaChangeCause.INGEST
    )

    return event.event_id


def _schema_changed_event_ids(commit: SchemaCommit) -> frozenset[str]:
    return frozenset(
        event.event_id for event in commit.events if isinstance(event, SchemaChanged)
    )


@dataclass(frozen=True, slots=True)
class _MemoKey:
    ref: TableRef
    fingerprint: str
    version_id: str | None
    cause: SchemaChangeCause


class SchemaCommitter:
    def __init__(
        self,
        catalog: OwnedCatalog,
        tables: TableCache,
        state: StateStore,
        archive: Archive,
        clock: Clock,
        storage_formats: StorageFormats | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        inline_snapshot_limit_bytes: int = INLINE_SNAPSHOT_LIMIT_BYTES,
    ) -> None:
        self._catalog = catalog
        self._tables = tables
        self._state = state
        self._clock = clock
        self._storage_formats = storage_formats or StorageFormats()
        self._decider = EvolutionDecider(self._storage_formats)
        self._max_attempts = max_attempts
        self._memo: dict[_MemoKey, SchemaCommit] = {}
        self._recovery = InterruptedIntents(state, tables)
        self._write_ahead = WriteAheadIntents(
            state, tables, SnapshotPreserver(archive, inline_snapshot_limit_bytes)
        )
        self._refreshes = RefreshCommits(
            tables, state, self._recovery, self._commit, self._settle_unless_not_owned
        )

    def commit(
        self, contract: TableContract, observed: Schema, sample: ObjectVersion
    ) -> SchemaCommit:
        return self._commit(contract, observed, sample, SchemaChangeCause.INGEST)

    def refresh(
        self,
        contract: TableContract,
        merged: Schema,
        sample: ObjectVersion,
        decide: TableDecider | None = None,
    ) -> SchemaCommit:
        return self._refreshes.refresh(contract, merged, sample, decide)

    def resume_refreshes(self, contract: TableContract) -> tuple[SchemaCommit, ...]:
        return self._refreshes.resume(contract)

    def approve_proposals(
        self, contract: TableContract, observed_fingerprints: Collection[str]
    ) -> tuple[str, ...]:
        return self._refreshes.approve(contract, observed_fingerprints)

    def _commit(
        self,
        contract: TableContract,
        observed: Schema,
        sample: ObjectVersion,
        cause: SchemaChangeCause,
        decide: TableDecider | None = None,
    ) -> SchemaCommit:
        ref = ref_of(contract)

        return self._unless_not_owned(
            ref,
            lambda: self._commit_owned(contract, ref, observed, sample, cause, decide),
        )

    def _settle_unless_not_owned(self, observation: Observation) -> SchemaCommit:
        return self._unless_not_owned(
            observation.ref, lambda: self._within_attempts(observation)
        )

    def _unless_not_owned(
        self, ref: TableRef, commit: Callable[[], SchemaCommit]
    ) -> SchemaCommit:
        try:
            return commit()
        except NotOwned:
            return SchemaCommit(CommitDecision.NOT_OWNED, self._tables.get(ref))

    def _commit_owned(
        self,
        contract: TableContract,
        ref: TableRef,
        observed: Schema,
        sample: ObjectVersion,
        cause: SchemaChangeCause,
        decide: TableDecider | None,
    ) -> SchemaCommit:
        table = self._owned_table(ref, contract)
        observation = self._project(contract, ref, observed, sample, cause, decide)
        key = _MemoKey(ref, observation.fingerprint, version_of(table), cause)
        if key in self._memo:
            return self._memo[key]

        return self._decide_and_memoise(key, observation)

    def confirm_delivered(
        self, ref: TableRef, delivered_event_ids: Collection[str]
    ) -> None:
        if not delivered_event_ids:
            return
        delivered = frozenset(delivered_event_ids)
        for record in tuple(self._state.changes(ref, ChangeStatus.APPLYING)):
            if _schema_changed_event_id(record) in delivered:
                self._state.record_change(record.with_status(ChangeStatus.APPLIED))
        self._forget_delivered(ref, delivered)

    def _forget_delivered(self, ref: TableRef, delivered: frozenset[str]) -> None:
        confirmed = [
            key
            for key, commit in self._memo.items()
            if key.ref == ref and delivered & _schema_changed_event_ids(commit)
        ]
        for key in confirmed:
            del self._memo[key]

    def _owned_table(
        self, ref: TableRef, contract: TableContract
    ) -> CatalogTable | None:
        table = self._tables.get(ref)
        if table is not None and not table.is_owned_by(contract.deployment):
            raise NotOwned(ref, table.owner, contract.deployment)

        return table

    def _project(
        self,
        contract: TableContract,
        ref: TableRef,
        observed: Schema,
        sample: ObjectVersion,
        cause: SchemaChangeCause,
        decide: TableDecider | None,
    ) -> Observation:
        schema = self._decider.project(contract, observed)

        return Observation(
            contract,
            ref,
            schema.fingerprint(),
            sample,
            cause,
            decide or self._deciding_on(contract, schema),
        )

    def _deciding_on(self, contract: TableContract, evidence: Schema) -> TableDecider:
        return lambda table: self._decider.decide(contract, table, evidence)

    def _decide_and_memoise(
        self, key: _MemoKey, observation: Observation
    ) -> SchemaCommit:
        result = self._within_attempts(observation)
        if result.decision not in _UNMEMOISED_DECISIONS:
            self._memo[key] = result

        return result

    def _within_attempts(self, observation: Observation) -> SchemaCommit:
        for _ in range(self._max_attempts):
            try:
                return self._attempt(observation)
            except CatalogConflict, StaleAttempt:
                self._tables.refresh(observation.ref)

        return SchemaCommit(
            CommitDecision.CONFLICTED, self._tables.get(observation.ref)
        )

    def _attempt(self, observation: Observation) -> SchemaCommit:
        table = self._owned_table(observation.ref, observation.contract)

        return self._settle(observation, table, observation.decide(table))

    def _settle(
        self,
        observation: Observation,
        table: CatalogTable | None,
        decision: EvolutionDecision,
    ) -> SchemaCommit:
        if table is None:
            return self._settle_missing_table(observation, decision)
        match decision:
            case EvolutionDecision(
                outcome=EvolutionOutcome.EVOLVE, target=Schema() as target
            ):
                return self._evolve(observation, table, decision, target)
            case EvolutionDecision(outcome=EvolutionOutcome.QUARANTINE):
                return self._quarantine(observation, table, decision)
            case _:
                return self._settle_without_schema_update(observation, table, decision)

    def _settle_missing_table(
        self, observation: Observation, decision: EvolutionDecision
    ) -> SchemaCommit:
        match decision:
            case EvolutionDecision(
                outcome=EvolutionOutcome.CREATE, target=Schema() as target
            ):
                return self._create(observation, target)
            case _:
                return self._announce_missing_table(observation)

    def _announce_missing_table(self, observation: Observation) -> SchemaCommit:
        announcement = SchemaQuarantined.table_missing(
            observation.ref, observation.sample, self._clock.now()
        )

        return SchemaCommit(CommitDecision.TABLE_MISSING, None, (announcement,))

    def _create(self, observation: Observation, target: Schema) -> SchemaCommit:
        now = self._clock.now()
        bootstrap = self._write_ahead.bootstrap(observation, target, now)
        new_table = self._storage_formats.new_table(observation.contract, target)
        self._catalog.create_table(new_table, change_id=bootstrap.change_id)
        table = self._tables.refresh(observation.ref)
        self._remember(observation, target, now)

        return SchemaCommit(CommitDecision.CREATED, table, (bootstrap,))

    def _evolve(
        self,
        observation: Observation,
        table: CatalogTable,
        decision: EvolutionDecision,
        target: Schema,
    ) -> SchemaCommit:
        now = self._clock.now()
        applying = self._write_ahead.evolution(
            observation, table, decision, target, now
        )
        self._update_or_supersede(observation, table, target, applying)
        refreshed = self._tables.refresh(observation.ref)
        self._remember(observation, target, now)
        changed = evolution_schema_changed(
            applying,
            table.schema.fingerprint(),
            target.fingerprint(),
            now,
            observation.cause,
        )
        proposals = self._propose(observation, refreshed, decision, now)

        return SchemaCommit(CommitDecision.EVOLVED, refreshed, (changed, *proposals))

    def _update_or_supersede(
        self,
        observation: Observation,
        table: CatalogTable,
        target: Schema,
        applying: ChangeRecord,
    ) -> None:
        try:
            self._catalog.update_schema(table, target, change_id=applying.id)
        except CatalogConflict:
            self._supersede_when_outrun(observation, applying)
            raise

    def _supersede_when_outrun(
        self, observation: Observation, applying: ChangeRecord
    ) -> None:
        fresh = self._tables.refresh(observation.ref)
        self._owned_table(observation.ref, observation.contract)
        if is_outrun(applying, fresh):
            self._state.record_change(applying.with_status(ChangeStatus.SUPERSEDED))

    def _quarantine(
        self,
        observation: Observation,
        table: CatalogTable,
        decision: EvolutionDecision,
    ) -> SchemaCommit:
        now = self._clock.now()
        resumed = self._recovery.resume(observation, table, now)
        changes = resolved_for(decision, decision.blocking + decision.proposed)
        quarantine_id = observation.change_id_at(table.version_id)
        record = observation.record(
            quarantine_id, ChangeStatus.QUARANTINED, changes, now
        )
        self._state.add_change(record)
        event = SchemaQuarantined(
            observation.ref, quarantine_id, changes, observation.sample, now
        )

        return SchemaCommit(CommitDecision.QUARANTINED, table, (*resumed, event))

    def _settle_without_schema_update(
        self,
        observation: Observation,
        table: CatalogTable,
        decision: EvolutionDecision,
    ) -> SchemaCommit:
        now = self._clock.now()
        resumed = self._recovery.resume(observation, table, now)
        proposals = self._propose(observation, table, decision, now)

        return SchemaCommit(
            self._decision_without_schema_update(resumed, proposals),
            table,
            resumed + proposals,
        )

    @staticmethod
    def _decision_without_schema_update(
        resumed: tuple[SchemaChanged, ...],
        proposals: tuple[SchemaChangeProposed, ...],
    ) -> CommitDecision:
        if any(event.cause is SchemaChangeCause.BOOTSTRAP for event in resumed):
            return CommitDecision.CREATED
        if resumed:
            return CommitDecision.EVOLVED
        if proposals:
            return CommitDecision.PROPOSED

        return CommitDecision.UNCHANGED

    def _propose(
        self,
        observation: Observation,
        table: CatalogTable | None,
        decision: EvolutionDecision,
        now: datetime,
    ) -> tuple[SchemaChangeProposed, ...]:
        if not decision.proposed:
            return ()
        changes = resolved_for(decision, decision.proposed)
        proposal_id = observation.change_id_at(version_of(table))
        record = observation.record(proposal_id, ChangeStatus.PROPOSED, changes, now)
        self._state.add_change(record)
        proposal = SchemaChangeProposed(
            observation.ref, proposal_id, changes, observation.sample, now
        )

        return (proposal,)

    def _remember(
        self, observation: Observation, schema: Schema, now: datetime
    ) -> None:
        self._state.remember_schema(observation.ref, schema, observation.sample, now)
