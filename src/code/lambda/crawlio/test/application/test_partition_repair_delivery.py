import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairOutcome,
    RepairPublishFailed,
)
from crawlio.domain.catalog import NewTable
from crawlio.domain.events import EventType, PartitionRemoved, SchemaChanged
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import ChangeStatus, PartitionStatus
from crawlio.ports.catalog import CatalogConflict
from crawlio.ports.event_sink import EventSink

from .application_fixtures import (
    CORRELATION_ID,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
)
from .partition_repair_fixtures import (
    ADDITIVE_CONTRACT,
    BOOTSTRAP_CONTRACT,
    CONTRACT,
    GRACE,
    LATER,
    REMOVAL_REASON,
    TICK,
    VALUES,
    BatchSink,
    OutageSink,
    Scene,
    envelope_ids,
    inventory_file,
    quantity_file,
)

REGISTER_REFUSALS = [
    pytest.param(frozenset({EventType.SCHEMA_CHANGED}), id="schema-changed-refused"),
    pytest.param(
        frozenset({EventType.PARTITION_AVAILABLE}), id="partition-available-refused"
    ),
    pytest.param(frozenset(EventType), id="everything-refused"),
]
REPAIR_RETRIES = [
    pytest.param(True, id="fresh-repair"),
    pytest.param(False, id="same-repair"),
]
REMOVAL_OUTAGE = frozenset({EventType.PARTITION_REMOVED})


class CreationRefusingCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.is_refusing = True

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        if self.is_refusing:
            raise CatalogConflict(table.ref)
        super().create_table(table, change_id=change_id)


def stage_evolving_register(scene: Scene) -> tuple[SchemaChanged, ReconcileItem]:
    before = scene.create_table()
    scene.put_data("part-0.parquet", quantity_file(2))

    return scene.quantity_added(before), scene.item(ReconcileAction.REGISTER)


def stage_bootstrapping_register(scene: Scene) -> tuple[SchemaChanged, ReconcileItem]:
    scene.put_data("part-0.parquet", inventory_file(2))

    return scene.bootstrap_event(), scene.item(ReconcileAction.REGISTER)


def retrying_repair(
    scene: Scene, sink: EventSink, first: PartitionRepair, *, is_fresh_repair: bool
) -> PartitionRepair:
    return scene.repair_publishing_to(sink) if is_fresh_repair else first


class TestRegisteringAnEvolvingPartitionAfterAPublishFailure:
    @pytest.mark.parametrize("refused", REGISTER_REFUSALS)
    def test_keeps_the_schema_change_applying_when_publishing_fails(
        self, refused: frozenset[EventType]
    ) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        changed, item = stage_evolving_register(scene)

        with pytest.raises(RepairPublishFailed):
            scene.repair_publishing_to(OutageSink(refused)).apply(item, CORRELATION_ID)

        assert scene.table().schema == INVENTORY_WITH_QUANTITY
        assert scene.change_statuses() == {changed.change_id: ChangeStatus.APPLYING}

    @pytest.mark.parametrize("is_fresh_repair", REPAIR_RETRIES)
    @pytest.mark.parametrize("refused", REGISTER_REFUSALS)
    def test_a_retry_publishes_the_same_schema_changed_id_and_then_applies_the_change(
        self, refused: frozenset[EventType], is_fresh_repair: bool
    ) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        changed, item = stage_evolving_register(scene)
        sink = OutageSink(refused)
        first = scene.repair_publishing_to(sink)
        with pytest.raises(RepairPublishFailed):
            first.apply(item, CORRELATION_ID)
        sink.recover()
        scene.lake.clock.advance(LATER)

        retrying = retrying_repair(scene, sink, first, is_fresh_repair=is_fresh_repair)
        outcome = retrying.apply(item, CORRELATION_ID)

        first_attempt, retry = sink.offered
        assert outcome is RepairOutcome.REGISTERED
        assert [envelope.type for envelope in first_attempt] == [
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        ]
        assert envelope_ids(retry) == envelope_ids(first_attempt)
        assert scene.envelope(changed, CORRELATION_ID).id in envelope_ids(retry)
        assert scene.change_statuses() == {changed.change_id: ChangeStatus.APPLIED}
        assert scene.catalog_locations() == {VALUES: scene.directory()}


class TestRegisteringAnEvolvingPartitionAgainAfterDelivery:
    @pytest.mark.parametrize("is_fresh_repair", REPAIR_RETRIES)
    def test_does_not_publish_the_schema_change_a_second_time(
        self, is_fresh_repair: bool
    ) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        changed, item = stage_evolving_register(scene)
        sink = BatchSink()
        first = scene.repair_publishing_to(sink)
        first.apply(item, CORRELATION_ID)
        scene.lake.clock.advance(LATER)

        retrying = retrying_repair(scene, sink, first, is_fresh_repair=is_fresh_repair)
        outcome = retrying.apply(item, CORRELATION_ID)

        assert outcome is RepairOutcome.REGISTERED
        assert [[envelope.type for envelope in batch] for batch in sink.batches] == [
            [EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE],
            [EventType.PARTITION_AVAILABLE],
        ]
        assert scene.change_statuses() == {changed.change_id: ChangeStatus.APPLIED}


class TestBootstrappingAPartitionAfterAPublishFailure:
    @pytest.mark.parametrize("refused", REGISTER_REFUSALS)
    def test_keeps_the_creation_applying_when_publishing_fails(
        self, refused: frozenset[EventType]
    ) -> None:
        scene = Scene(BOOTSTRAP_CONTRACT)
        bootstrapped, item = stage_bootstrapping_register(scene)

        with pytest.raises(RepairPublishFailed):
            scene.repair_publishing_to(OutageSink(refused)).apply(item, CORRELATION_ID)

        assert scene.table().schema == INVENTORY_SCHEMA
        assert scene.change_statuses() == {
            bootstrapped.change_id: ChangeStatus.APPLYING
        }

    @pytest.mark.parametrize("is_fresh_repair", REPAIR_RETRIES)
    @pytest.mark.parametrize("refused", REGISTER_REFUSALS)
    def test_a_retry_publishes_the_same_bootstrap_event_id_and_then_confirms_the_creation(
        self, refused: frozenset[EventType], is_fresh_repair: bool
    ) -> None:
        scene = Scene(BOOTSTRAP_CONTRACT)
        bootstrapped, item = stage_bootstrapping_register(scene)
        sink = OutageSink(refused)
        first = scene.repair_publishing_to(sink)
        with pytest.raises(RepairPublishFailed):
            first.apply(item, CORRELATION_ID)
        sink.recover()
        scene.lake.clock.advance(LATER)

        retrying = retrying_repair(scene, sink, first, is_fresh_repair=is_fresh_repair)
        outcome = retrying.apply(item, CORRELATION_ID)

        first_attempt, retry = sink.offered
        assert outcome is RepairOutcome.REGISTERED
        assert [envelope.type for envelope in first_attempt] == [
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        ]
        assert envelope_ids(retry) == envelope_ids(first_attempt)
        assert scene.envelope(bootstrapped, CORRELATION_ID).id in envelope_ids(retry)
        assert scene.change_statuses() == {bootstrapped.change_id: ChangeStatus.APPLIED}
        assert scene.catalog_locations() == {VALUES: scene.directory()}


class TestBootstrappingAPartitionAgainAfterDelivery:
    @pytest.mark.parametrize("is_fresh_repair", REPAIR_RETRIES)
    def test_does_not_publish_the_bootstrap_event_a_second_time(
        self, is_fresh_repair: bool
    ) -> None:
        scene = Scene(BOOTSTRAP_CONTRACT)
        bootstrapped, item = stage_bootstrapping_register(scene)
        sink = BatchSink()
        first = scene.repair_publishing_to(sink)
        first.apply(item, CORRELATION_ID)
        scene.lake.clock.advance(LATER)

        retrying = retrying_repair(scene, sink, first, is_fresh_repair=is_fresh_repair)
        outcome = retrying.apply(item, CORRELATION_ID)

        assert outcome is RepairOutcome.REGISTERED
        assert [[envelope.type for envelope in batch] for batch in sink.batches] == [
            [EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE],
            [EventType.PARTITION_AVAILABLE],
        ]
        assert scene.change_statuses() == {bootstrapped.change_id: ChangeStatus.APPLIED}


class TestBootstrappingAPartitionWhoseCreationIsRefused:
    def setup_method(self) -> None:
        self.catalog = CreationRefusingCatalog()
        self.scene = Scene.over_catalog(BOOTSTRAP_CONTRACT, self.catalog)
        self.bootstrapped, self.item = stage_bootstrapping_register(self.scene)

    def test_reports_the_conflict_and_keeps_the_creation_applying_without_publishing(
        self,
    ) -> None:
        outcome = self.scene.apply(self.item)

        assert outcome is RepairOutcome.CONFLICTED
        assert self.scene.lake.table(self.scene.contract) is None
        assert self.scene.published() == ()
        assert self.scene.change_statuses() == {
            self.bootstrapped.change_id: ChangeStatus.APPLYING
        }

    def test_a_retry_publishes_the_bootstrap_event_and_then_confirms_the_creation(
        self,
    ) -> None:
        self.scene.apply(self.item)
        self.catalog.is_refusing = False

        outcome = self.scene.apply(self.item)

        published = self.scene.published()
        assert outcome is RepairOutcome.REGISTERED
        assert [envelope.type for envelope in published] == [
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        ]
        assert published[0] == self.scene.envelope(self.bootstrapped)
        assert self.scene.change_statuses() == {
            self.bootstrapped.change_id: ChangeStatus.APPLIED
        }
        assert self.scene.catalog_locations() == {VALUES: self.scene.directory()}


class TestRemovingAPartitionAfterAPublishFailure:
    def test_keeps_the_state_unremoved_while_the_partition_is_already_gone(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)

        with pytest.raises(RepairPublishFailed):
            scene.repair_publishing_to(OutageSink(REMOVAL_OUTAGE)).apply(
                item, CORRELATION_ID
            )

        state = scene.partition_state()
        assert scene.catalog_locations() == {}
        assert state is not None
        assert state.status is PartitionStatus.EMPTY_CANDIDATE
        assert state.empty_since == NOW - GRACE

    @pytest.mark.parametrize("is_fresh_repair", REPAIR_RETRIES)
    def test_a_retry_publishes_the_same_event_and_then_removes_the_state(
        self, is_fresh_repair: bool
    ) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)
        sink = OutageSink(REMOVAL_OUTAGE)
        first = scene.repair_publishing_to(sink)
        with pytest.raises(RepairPublishFailed):
            first.apply(item, CORRELATION_ID)
        sink.recover()
        scene.lake.clock.advance(LATER)

        retrying = retrying_repair(scene, sink, first, is_fresh_repair=is_fresh_repair)
        outcome = retrying.apply(item, CORRELATION_ID)

        event = PartitionRemoved(
            scene.partition_ref(), scene.directory(), REMOVAL_REASON, NOW
        )
        state = scene.partition_state()
        assert outcome is RepairOutcome.REMOVED
        assert sink.offered == [
            (scene.envelope(event, CORRELATION_ID),),
            (scene.envelope(event, CORRELATION_ID),),
        ]
        assert state is not None
        assert state.status is PartitionStatus.REMOVED
        assert scene.catalog_locations() == {}

    def test_skips_a_candidate_whose_data_reappeared_after_the_failed_attempt(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)
        with pytest.raises(RepairPublishFailed):
            scene.repair_publishing_to(OutageSink(REMOVAL_OUTAGE)).apply(
                item, CORRELATION_ID
            )
        scene.put_data("part-0.parquet", inventory_file(1))
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before


class TestRemovingAPartitionAgainAfterDelivery:
    @pytest.mark.parametrize("is_fresh_repair", REPAIR_RETRIES)
    def test_skips_it_without_publishing_a_second_time(
        self, is_fresh_repair: bool
    ) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)
        sink = BatchSink()
        first = scene.repair_publishing_to(sink)
        first.apply(item, CORRELATION_ID)
        scene.lake.clock.advance(LATER)

        retrying = retrying_repair(scene, sink, first, is_fresh_repair=is_fresh_repair)
        outcome = retrying.apply(item, CORRELATION_ID)

        state = scene.partition_state()
        assert outcome is RepairOutcome.SKIPPED
        assert len(sink.batches) == 1
        assert state is not None
        assert state.status is PartitionStatus.REMOVED

    @pytest.mark.parametrize("is_still_in_catalog", [True, False])
    def test_skips_a_partition_whose_state_is_already_removed(
        self, is_still_in_catalog: bool
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        if is_still_in_catalog:
            scene.register_in_catalog()
        scene.save_removed_state(NOW - GRACE - TICK)
        item = scene.item(ReconcileAction.REMOVE)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before
        assert scene.published() == ()
