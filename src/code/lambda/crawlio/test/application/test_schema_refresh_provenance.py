from dataclasses import replace
from datetime import timedelta

from crawlio.domain.events import EventOrigin, EventType
from crawlio.domain.state import ChangeStatus

from .application_fixtures import ADDITIVE, INVENTORY_WITH_QUANTITY, table_contract
from .ingest_fixtures import QUANTITY_FILE
from .provenance_fixtures import (
    NOTIFICATION_PROVENANCE,
    RECONCILE_PROVENANCE,
    ProvenanceRefreshScene,
    operator_provenance,
    provenance_of_envelope,
)
from .refresh_fixtures import (
    INVENTORY_FILE,
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_WEIGHT,
    PRICE_FILE,
)

SPACING = timedelta(minutes=1)


class TestAFreshRefresh:
    def setup_method(self) -> None:
        self.scene = ProvenanceRefreshScene(table_contract(evolution=ADDITIVE))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)

    def test_stores_the_operator_provenance_of_the_apply_in_the_change_record(
        self,
    ) -> None:
        self.scene.apply(self.scene.from_files(self.version), "refresh-5")

        (record,) = self.scene.changes()
        assert record.status is ChangeStatus.APPLIED
        assert record.provenance == operator_provenance(
            self.scene.contract, "refresh-5"
        )

    def test_delivers_the_change_with_the_operator_provenance_of_the_apply(
        self,
    ) -> None:
        self.scene.apply(self.scene.from_files(self.version), "refresh-5")

        assert self.scene.delivered_provenances() == [
            operator_provenance(self.scene.contract, "refresh-5")
        ]


class TestAStrandedRefreshFinishedByALaterApply:
    def setup_method(self) -> None:
        self.scene = ProvenanceRefreshScene(table_contract(evolution=ADDITIVE))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.version)
        self.scene.crash_refresh(self.version, "refresh-1")
        (self.stranded,) = self.scene.changes()

    def test_starts_with_the_change_applying_under_the_first_apply(self) -> None:
        assert self.stranded.status is ChangeStatus.APPLYING
        assert self.stranded.provenance == operator_provenance(
            self.scene.contract, "refresh-1"
        )
        assert self.scene.sink.attempts == []

    def test_delivers_it_with_the_provenance_of_the_first_apply(self) -> None:
        self.scene.apply(self.source, "refresh-2")

        [envelope] = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert envelope.detail["changeId"] == self.stranded.id
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == "refresh-1"
        assert provenance_of_envelope(envelope) == operator_provenance(
            self.scene.contract, "refresh-1"
        )

    def test_keeps_the_first_provenance_in_the_record_it_finishes(self) -> None:
        self.scene.apply(self.source, "refresh-2")

        (record,) = self.scene.changes()
        assert record.id == self.stranded.id
        assert record.status is ChangeStatus.APPLIED
        assert record.provenance == operator_provenance(
            self.scene.contract, "refresh-1"
        )


class TestAStrandedIntentFirstEmittedByIngest:
    def setup_method(self) -> None:
        self.scene = ProvenanceRefreshScene(table_contract(evolution=ADDITIVE))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.version)
        self.scene.crash_refresh(self.version, "refresh-1")
        (crashed,) = self.scene.changes()
        self.stranded = replace(crashed, provenance=NOTIFICATION_PROVENANCE)
        self.scene.lake.state.record_change(self.stranded)

    def test_keeps_the_ingest_provenance_when_refresh_finishes_it(self) -> None:
        self.scene.apply(self.source, "refresh-2")

        [envelope] = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert envelope.detail["changeId"] == self.stranded.id
        assert provenance_of_envelope(envelope) == NOTIFICATION_PROVENANCE
        assert envelope.origin is EventOrigin.NOTIFICATION
        assert envelope.correlation_id == "notification-1"

    def test_settles_the_record_with_the_ingest_provenance(self) -> None:
        self.scene.apply(self.source, "refresh-2")

        (record,) = self.scene.changes()
        assert record.status is ChangeStatus.APPLIED
        assert record.provenance == NOTIFICATION_PROVENANCE


class TestSeveralStrandedIntents:
    def setup_method(self) -> None:
        self.scene = ProvenanceRefreshScene(table_contract(evolution=ADDITIVE))
        self.first_at = self.scene.lake.clock.now()
        self.scene.seed_refresh_intent(
            INVENTORY_WITH_QUANTITY, NOTIFICATION_PROVENANCE, self.first_at
        )
        self.scene.seed_refresh_intent(
            INVENTORY_WITH_PRICE, RECONCILE_PROVENANCE, self.first_at + SPACING
        )
        self.scene.seed_refresh_intent(
            INVENTORY_WITH_WEIGHT, NOTIFICATION_PROVENANCE, self.first_at + 2 * SPACING
        )
        self.source = self.scene.from_files(
            self.scene.put("inventory.parquet", INVENTORY_FILE)
        )

    def test_delivers_each_change_with_its_own_provenance_in_creation_order(
        self,
    ) -> None:
        self.scene.apply(self.source, "refresh-2")

        assert self.scene.delivered_provenances() == [
            NOTIFICATION_PROVENANCE,
            RECONCILE_PROVENANCE,
            NOTIFICATION_PROVENANCE,
        ]

    def test_delivers_the_changes_in_creation_order(self) -> None:
        self.scene.apply(self.source, "refresh-2")

        ids_in_creation_order = [
            change.id
            for change in sorted(
                self.scene.changes(), key=lambda change: change.created_at
            )
        ]
        assert self.scene.delivered_change_ids() == ids_in_creation_order

    def test_settles_every_change(self) -> None:
        self.scene.apply(self.source, "refresh-2")

        assert set(self.scene.change_statuses().values()) == {ChangeStatus.APPLIED}


class TestAStrandedRefreshFollowedByAFreshEvolution:
    def setup_method(self) -> None:
        self.scene = ProvenanceRefreshScene(table_contract(evolution=ADDITIVE))
        quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.scene.crash_refresh(quantity, "refresh-1")
        (self.stranded,) = self.scene.changes()
        self.price = self.scene.put("price.parquet", PRICE_FILE)

    def test_delivers_the_stranded_change_then_the_new_one_each_with_its_provenance(
        self,
    ) -> None:
        self.scene.apply(self.scene.from_files(self.price), "refresh-2")

        envelopes = self.scene.delivered(EventType.SCHEMA_CHANGED)
        first, *_ = envelopes
        assert first.detail["changeId"] == self.stranded.id
        assert [provenance_of_envelope(envelope) for envelope in envelopes] == [
            operator_provenance(self.scene.contract, "refresh-1"),
            operator_provenance(self.scene.contract, "refresh-2"),
        ]

    def test_stores_the_new_provenance_only_in_the_new_record(self) -> None:
        self.scene.apply(self.scene.from_files(self.price), "refresh-2")

        provenances = {change.id: change.provenance for change in self.scene.changes()}
        assert provenances[self.stranded.id] == operator_provenance(
            self.scene.contract, "refresh-1"
        )
        assert [
            provenance
            for change_id, provenance in provenances.items()
            if change_id != self.stranded.id
        ] == [operator_provenance(self.scene.contract, "refresh-2")]
