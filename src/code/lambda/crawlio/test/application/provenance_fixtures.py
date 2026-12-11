import hashlib
import json
from dataclasses import replace
from datetime import datetime

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.application.event_delivery import EventDelivery, Provenance
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.application.rollback import RollbackError
from crawlio.application.schema_committer import SchemaCommit, SchemaCommitter
from crawlio.application.schema_observation import change_id
from crawlio.application.schema_refresh import SchemaRefresh
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CHANGE_ID_PARAMETER, CatalogTable
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.events import (
    Envelope,
    EventOrigin,
    EventType,
    SchemaChangeCause,
    SchemaChanged,
    SchemaChangeProposed,
)
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import INVENTORY_WITH_QUANTITY
from .empty_evidence_fixtures import INSPECTORS
from .landing_fixtures import parameters_without_stamp
from .refresh_fixtures import QUANTITY_ADDED, RefreshScene
from .rollback_fixtures import (
    COMPARATOR,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    LATER_ID,
    OPERATOR_CORRELATION_ID,
    ORIGINAL_ID,
    SAMPLE_OBJECT,
    RollbackScene,
    applied,
    rollback_record_for,
)
from .schema_committer_fixtures import CrashingCatalog
from .schema_committer_fixtures import SimulatedCrash as CatalogCrash

NOTIFICATION_PROVENANCE = Provenance(
    TableMode.ACTIVE, EventOrigin.NOTIFICATION, "notification-1"
)
RECONCILE_PROVENANCE = Provenance(
    TableMode.ACTIVE, EventOrigin.RECONCILE, "reconcile-2"
)
OPERATOR_PROVENANCE = Provenance(TableMode.ACTIVE, EventOrigin.OPERATOR, "operator-3")
FALLBACK_PROVENANCE = Provenance(TableMode.ACTIVE, EventOrigin.OPERATOR, "fallback-9")

BEFORE_CREATION = CrashPoint(PortCall.CATALOG_CREATE_TABLE, CrashTiming.BEFORE)
AFTER_CREATION = CrashPoint(PortCall.CATALOG_CREATE_TABLE, CrashTiming.AFTER)
BEFORE_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE)
AFTER_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.AFTER)


def staged_proposal_id_of(applying_id: str) -> str:
    encoded = json.dumps([applying_id, "proposed"], separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


def provenance_of_envelope(envelope: Envelope) -> Provenance:
    return Provenance(envelope.mode, envelope.origin, envelope.correlation_id)


def changed_events_of(result: SchemaCommit) -> list[SchemaChanged]:
    return [event for event in result.events if isinstance(event, SchemaChanged)]


def proposed_events_of(result: SchemaCommit) -> list[SchemaChangeProposed]:
    return [event for event in result.events if isinstance(event, SchemaChangeProposed)]


class ProvenanceRefreshScene(RefreshScene):
    def start_new_invocation(self) -> None:
        super().start_new_invocation()
        self.refresh = SchemaRefresh(
            registry=self.registry,
            catalog=self.owned,
            objects=self.objects,
            receipts=self.lake.receipts,
            integrity=ObjectIntegrity(self.objects, INSPECTORS),
            committer=SchemaCommitter(
                self.owned,
                TableCache(self.owned),
                self.lake.state,
                self.lake.archive,
                self.lake.clock,
            ),
            delivery=EventDelivery(
                SinkRouter([SinkRoute(self.sink)]), self.lake.envelopes
            ),
        )

    def crash_refresh(self, version: ObjectVersion, correlation_id: str) -> None:
        self.use_catalog(CrashingCatalog(self.lake.catalog, True))
        with pytest.raises(CatalogCrash):
            self.apply(self.from_files(version), correlation_id)
        self.use_catalog(self.catalog)

    def seed_refresh_intent(
        self,
        observed: Schema,
        provenance: Provenance | None,
        created_at: datetime,
    ) -> ChangeRecord:
        fingerprint = observed.fingerprint()
        record = ChangeRecord(
            id=change_id(self.ref, fingerprint, None, SchemaChangeCause.REFRESH),
            table=self.ref,
            status=ChangeStatus.APPLYING,
            changes=applied((QUANTITY_ADDED,)),
            observed_fingerprint=fingerprint,
            sample_object=SAMPLE_OBJECT,
            previous_snapshot=InlineSnapshot.of(self.table().snapshot),
            created_at=created_at,
            provenance=provenance,
        )
        self.lake.state.record_change(record)

        return record

    def delivered_provenances(self) -> list[Provenance]:
        return [
            provenance_of_envelope(envelope)
            for envelope in self.delivered(EventType.SCHEMA_CHANGED)
        ]

    def record_of(self, change_id: str) -> ChangeRecord:
        record = self.lake.state.find_change(self.ref, change_id)
        assert record is not None, f"no change {change_id}"

        return record


def stamped_evolve(
    scene: RollbackScene,
    change_id: str = ORIGINAL_ID,
    target: Schema = INVENTORY_WITH_QUANTITY,
    status: ChangeStatus = ChangeStatus.APPLIED,
) -> ChangeRecord:
    before = scene.current()
    scene.catalog.update_schema(before, target, change_id=change_id)
    record = ChangeRecord(
        id=change_id,
        table=scene.ref,
        status=status,
        changes=applied(COMPARATOR.compare(before.schema, target).changes),
        observed_fingerprint=target.fingerprint(),
        sample_object=SAMPLE_OBJECT,
        previous_snapshot=InlineSnapshot.of(before.snapshot),
        created_at=scene.clock.now(),
        base_version_id=before.version_id,
        target_fingerprint=target.fingerprint(),
        base_change_id=before.change_id,
        base_fingerprint=before.schema.fingerprint(),
    )
    scene.state.seed(record)

    return record


def overwrite_stamp(scene: RollbackScene, stamp: str | None) -> None:
    stored = scene.catalog._tables[scene.ref]
    parameters = parameters_without_stamp(stored.definition.parameters)
    if stamp is not None:
        parameters = {**parameters, CHANGE_ID_PARAMETER: stamp}
    scene.catalog._tables[scene.ref] = replace(
        stored, definition=replace(stored.definition, parameters=parameters)
    )


def external_write(
    scene: RollbackScene, target: Schema, stamp: str | None = None
) -> CatalogTable:
    scene.catalog.update_schema(scene.current(), target)
    overwrite_stamp(scene, stamp)

    return scene.current()


def operator_provenance(
    contract: TableContract, correlation_id: str = OPERATOR_CORRELATION_ID
) -> Provenance:
    return Provenance(contract.mode, EventOrigin.OPERATOR, correlation_id)


def staged_rollback_for(
    scene: RollbackScene,
    original: ChangeRecord,
    before: CatalogTable,
    status: ChangeStatus,
    created_at: datetime,
    correlation_id: str = OPERATOR_CORRELATION_ID,
) -> ChangeRecord:
    return replace(
        rollback_record_for(original, before, status, created_at),
        target_fingerprint=original.base_fingerprint,
        provenance=operator_provenance(scene.contract, correlation_id),
        base_change_id=(before.change_id or "").strip() or None,
        base_fingerprint=before.schema.fingerprint(),
    )


def rollback_envelopes(scene: RollbackScene) -> list[Envelope]:
    return [
        envelope
        for envelope in scene.sink.published
        if envelope.type is EventType.SCHEMA_CHANGED
    ]


def crash_before_restoring(scene: RollbackScene, change_id: str) -> None:
    scene.catalog.crash_before_restore = True
    scene.interrupted_apply(change_id)


def crash_after_restoring(scene: RollbackScene, change_id: str) -> None:
    scene.catalog.crash_after_restore = True
    scene.interrupted_apply(change_id)


def refusal_of_apply(
    scene: RollbackScene,
    change_id: str,
    correlation_id: str = OPERATOR_CORRELATION_ID,
) -> RollbackError:
    with pytest.raises(RollbackError) as refusal:
        scene.apply(change_id, correlation_id)

    return refusal.value


def stamped_write(
    scene: RollbackScene,
    target: Schema = INVENTORY_WITH_QUANTITY_AND_PRICE,
    stamp: str = LATER_ID,
) -> CatalogTable:
    scene.catalog.update_schema(scene.current(), target, change_id=stamp)

    return scene.current()
