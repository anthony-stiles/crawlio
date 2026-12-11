import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import ADDITIVE, INVENTORY_WITH_QUANTITY, table_contract
from .ingest_fixtures import QUANTITY_FILE
from .refresh_fixtures import RefreshScene
from .schema_committer_fixtures import CrashingCatalog, SimulatedCrash

QUANTITY_FINGERPRINT = INVENTORY_WITH_QUANTITY.fingerprint()


def schema_changes_on_ingest_sink(scene: RefreshScene) -> list[Envelope]:
    return [
        envelope
        for envelope in scene.lake.sink.published
        if envelope.type is EventType.SCHEMA_CHANGED
    ]


def partitions_on_ingest_sink(scene: RefreshScene) -> list[Envelope]:
    return [
        envelope
        for envelope in scene.lake.sink.published
        if envelope.type is EventType.PARTITION_AVAILABLE
    ]


def crash_ingest(scene: RefreshScene, version: ObjectVersion, *, writes: bool) -> None:
    scene.use_catalog(CrashingCatalog(scene.lake.catalog, writes))
    scene.ingest(version)
    scene.use_catalog(scene.catalog)


def crash_refresh(scene: RefreshScene, version: ObjectVersion, *, writes: bool) -> None:
    scene.use_catalog(CrashingCatalog(scene.lake.catalog, writes))
    with pytest.raises(SimulatedCrash):
        scene.apply(scene.from_files(version))
    scene.use_catalog(scene.catalog)


def only_change(scene: RefreshScene) -> ChangeRecord:
    [change] = scene.changes()

    return change


class TestRefreshLeavesACrashedIngestChangeForIngest:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.version)
        crash_ingest(self.scene, self.version, writes=True)
        self.interrupted = only_change(self.scene)

    def test_starts_with_the_ingest_write_landed_and_its_change_applying(self) -> None:
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY
        assert self.interrupted.status is ChangeStatus.APPLYING
        assert self.interrupted.observed_fingerprint == QUANTITY_FINGERPRINT
        assert schema_changes_on_ingest_sink(self.scene) == []

    def test_reports_the_table_unchanged(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.approved == ()

    def test_publishes_no_refresh_event(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.sink.attempts == []

    def test_leaves_the_ingest_change_applying(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.change_statuses() == {
            self.interrupted.id: ChangeStatus.APPLYING
        }

    def test_lets_ingest_publish_the_change_as_a_notification_event(self) -> None:
        self.scene.apply(self.source)

        self.scene.ingest(self.version)

        envelopes = schema_changes_on_ingest_sink(self.scene)
        assert [envelope.detail["changeId"] for envelope in envelopes] == [
            self.interrupted.id
        ]
        assert [envelope.detail["cause"] for envelope in envelopes] == ["ingest"]
        assert [envelope.origin for envelope in envelopes] == [EventOrigin.NOTIFICATION]
        assert self.scene.change_statuses() == {
            self.interrupted.id: ChangeStatus.APPLIED
        }

    def test_publishes_the_data_after_ingest_finishes_its_change(self) -> None:
        self.scene.apply(self.source)

        self.scene.ingest(self.version)

        assert len(partitions_on_ingest_sink(self.scene)) == 1
        assert self.scene.sink.attempts == []


class TestIngestLeavesACrashedRefreshChangeForRefresh:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.version)
        crash_refresh(self.scene, self.version, writes=True)
        self.interrupted = only_change(self.scene)

    def test_starts_with_the_refresh_write_landed_and_its_change_applying(self) -> None:
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY
        assert self.interrupted.status is ChangeStatus.APPLYING
        assert self.interrupted.observed_fingerprint == QUANTITY_FINGERPRINT
        assert self.scene.sink.attempts == []

    def test_publishes_no_schema_change_when_ingest_registers_the_file(self) -> None:
        self.scene.ingest(self.version)

        assert schema_changes_on_ingest_sink(self.scene) == []
        assert len(partitions_on_ingest_sink(self.scene)) == 1

    def test_leaves_the_refresh_change_applying(self) -> None:
        self.scene.ingest(self.version)

        assert self.scene.change_statuses() == {
            self.interrupted.id: ChangeStatus.APPLYING
        }

    def test_lets_the_refresh_retry_publish_the_change_as_an_operator_event(
        self,
    ) -> None:
        self.scene.ingest(self.version)

        result = self.scene.apply(self.source)

        envelopes = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert result.decision is CommitDecision.EVOLVED
        assert [envelope.detail["changeId"] for envelope in envelopes] == [
            self.interrupted.id
        ]
        assert [envelope.detail["cause"] for envelope in envelopes] == ["refresh"]
        assert [envelope.origin for envelope in envelopes] == [EventOrigin.OPERATOR]
        assert self.scene.change_statuses() == {
            self.interrupted.id: ChangeStatus.APPLIED
        }

    def test_publishes_the_change_exactly_once_across_ingest_and_the_retry(
        self,
    ) -> None:
        self.scene.ingest(self.version)
        self.scene.apply(self.source)

        assert schema_changes_on_ingest_sink(self.scene) == []
        assert self.scene.delivered_change_ids() == [self.interrupted.id]


class TestOnlyTheFirstToRetryPublishesWhenBothCrashed:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.version)
        crash_ingest(self.scene, self.version, writes=False)
        [self.ingest_change] = self.scene.changes()
        crash_refresh(self.scene, self.version, writes=True)
        [self.refresh_change] = [
            change
            for change in self.scene.changes()
            if change.id != self.ingest_change.id
        ]

    def test_starts_with_two_applying_changes_for_the_same_evidence(self) -> None:
        assert self.scene.change_statuses() == {
            self.ingest_change.id: ChangeStatus.APPLYING,
            self.refresh_change.id: ChangeStatus.APPLYING,
        }

    def test_publishes_the_ingest_change_under_the_ingest_cause(self) -> None:
        self.scene.ingest(self.version)

        [envelope] = schema_changes_on_ingest_sink(self.scene)
        assert envelope.detail["changeId"] == self.ingest_change.id
        assert envelope.detail["cause"] == "ingest"
        assert envelope.origin is EventOrigin.NOTIFICATION

    def test_publishes_the_refresh_change_under_the_refresh_cause(self) -> None:
        self.scene.apply(self.source)

        [envelope] = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert envelope.detail["changeId"] == self.refresh_change.id
        assert envelope.detail["cause"] == "refresh"
        assert envelope.origin is EventOrigin.OPERATOR

    def test_supersedes_the_refresh_change_when_ingest_retries_before_refresh(
        self,
    ) -> None:
        self.scene.ingest(self.version)
        self.scene.apply(self.source)

        assert self.scene.change_statuses() == {
            self.ingest_change.id: ChangeStatus.APPLIED,
            self.refresh_change.id: ChangeStatus.SUPERSEDED,
        }

    def test_emits_one_schema_change_of_ingest_when_ingest_retries_before_refresh(
        self,
    ) -> None:
        self.scene.ingest(self.version)
        self.scene.apply(self.source)

        [envelope] = schema_changes_on_ingest_sink(self.scene)
        assert envelope.detail["changeId"] == self.ingest_change.id
        assert envelope.detail["cause"] == "ingest"
        assert self.scene.delivered(EventType.SCHEMA_CHANGED) == []

    def test_supersedes_the_ingest_change_when_refresh_retries_before_ingest(
        self,
    ) -> None:
        self.scene.apply(self.source)
        self.scene.ingest(self.version)

        assert self.scene.change_statuses() == {
            self.ingest_change.id: ChangeStatus.SUPERSEDED,
            self.refresh_change.id: ChangeStatus.APPLIED,
        }

    def test_emits_one_schema_change_of_refresh_when_refresh_retries_before_ingest(
        self,
    ) -> None:
        self.scene.apply(self.source)
        self.scene.ingest(self.version)

        [envelope] = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert envelope.detail["changeId"] == self.refresh_change.id
        assert envelope.detail["cause"] == "refresh"
        assert schema_changes_on_ingest_sink(self.scene) == []
