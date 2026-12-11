from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from crawlio.application.change_snapshots import SnapshotPreserver
from crawlio.application.intent_recovery import is_superseded
from crawlio.application.schema_observation import (
    Observation,
    StaleAttempt,
    resolved_for,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import SchemaChanged
from crawlio.domain.evolution import (
    EvolutionAction,
    EvolutionDecision,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.ports.state_store import StateStore

_NEVER_REOPENED = frozenset({ChangeStatus.APPLIED, ChangeStatus.ROLLED_BACK})


def _applied(changes: tuple[SchemaChange, ...]) -> tuple[ResolvedChange, ...]:
    return tuple(
        ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
        for change in changes
    )


def _in_row_of(applying: ChangeRecord, existing: ChangeRecord) -> ChangeRecord:
    return replace(applying, created_at=existing.created_at)


def _targets_another_schema(record: ChangeRecord, target_fingerprint: str) -> bool:
    return (
        record.base_version_id is not None
        and record.target_fingerprint is not None
        and record.target_fingerprint != target_fingerprint
    )


class WriteAheadIntents:
    def __init__(
        self, state: StateStore, tables: TableCache, snapshots: SnapshotPreserver
    ) -> None:
        self._state = state
        self._tables = tables
        self._snapshots = snapshots

    def bootstrap(
        self, observation: Observation, target: Schema, now: datetime
    ) -> SchemaChanged:
        bootstrap = SchemaChanged.bootstrap(
            observation.ref,
            observation.change_id_at(None),
            target,
            target.fingerprint(),
            now,
        )
        self._write(
            observation.ref,
            bootstrap.change_id,
            None,
            bootstrap.fingerprint,
            lambda: self._applying_bootstrap(observation, bootstrap),
        )

        return bootstrap

    def evolution(
        self,
        observation: Observation,
        table: CatalogTable,
        decision: EvolutionDecision,
        target: Schema,
        now: datetime,
    ) -> ChangeRecord:
        identity = observation.change_id_at(table.version_id)

        return self._write(
            observation.ref,
            identity,
            table,
            target.fingerprint(),
            lambda: self._applying_evolution(
                observation, table, decision, target, identity, now
            ),
        )

    @staticmethod
    def _applying_bootstrap(
        observation: Observation, bootstrap: SchemaChanged
    ) -> ChangeRecord:
        return observation.record(
            bootstrap.change_id,
            ChangeStatus.APPLYING,
            _applied(bootstrap.changes),
            bootstrap.occurred_at,
            target_fingerprint=bootstrap.fingerprint,
        )

    def _applying_evolution(
        self,
        observation: Observation,
        table: CatalogTable,
        decision: EvolutionDecision,
        target: Schema,
        identity: str,
        now: datetime,
    ) -> ChangeRecord:
        return observation.record(
            identity,
            ChangeStatus.APPLYING,
            resolved_for(decision, decision.applied),
            now,
            self._snapshots.preserve(table, identity),
            base_version_id=table.version_id,
            target_fingerprint=target.fingerprint(),
        )

    def _write(
        self,
        ref: TableRef,
        identity: str,
        decided_on: CatalogTable | None,
        target_fingerprint: str,
        build: Callable[[], ChangeRecord],
    ) -> ChangeRecord:
        existing = self._state.find_change(ref, identity)
        if existing is None:
            return self._add_applying(build())
        if existing.status is ChangeStatus.APPLYING:
            return self._reuse_or_replace(existing, target_fingerprint, build)
        if existing.status in _NEVER_REOPENED:
            self._require_table_unchanged(ref, decided_on)

        return self._record_applying(_in_row_of(build(), existing))

    def _require_table_unchanged(
        self, ref: TableRef, decided_on: CatalogTable | None
    ) -> None:
        if self._tables.refresh(ref) != decided_on:
            raise StaleAttempt

    def _reuse_or_replace(
        self,
        applying: ChangeRecord,
        target_fingerprint: str,
        build: Callable[[], ChangeRecord],
    ) -> ChangeRecord:
        if not _targets_another_schema(applying, target_fingerprint):
            return applying
        if not is_superseded(applying, self._tables.refresh(applying.table)):
            raise StaleAttempt

        return self._record_applying(_in_row_of(build(), applying))

    def _add_applying(self, applying: ChangeRecord) -> ChangeRecord:
        if not self._state.add_change(applying):
            raise StaleAttempt

        return applying

    def _record_applying(self, applying: ChangeRecord) -> ChangeRecord:
        self._state.record_change(applying)

        return applying
