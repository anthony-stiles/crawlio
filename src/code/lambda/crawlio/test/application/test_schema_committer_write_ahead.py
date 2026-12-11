from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, CrashTiming, PortCall
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.evolution import ChangeKind, EvolutionPolicy, SchemaChange
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.state import ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    STRICT,
)
from .schema_committer_fixtures import QUANTITY_ADDED
from .stale_applying_fixtures import (
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    INVENTORY_WITH_REGION,
    REOPENABLE_STATUSES,
    ReportedVersionCatalog,
    Scene,
)

BEFORE_CREATION = CrashPoint(PortCall.CATALOG_CREATE_TABLE, CrashTiming.BEFORE)
AFTER_CREATION = CrashPoint(PortCall.CATALOG_CREATE_TABLE, CrashTiming.AFTER)
BEFORE_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE)
AFTER_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.AFTER)
LATER = timedelta(minutes=5)
EARLIER = timedelta(hours=2)
PRICE_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "price", None, PrimitiveType("double")
)


class TestBootstrapBaseAndTarget:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)

    def test_records_no_base_version_and_the_created_schema_as_target(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        (record,) = self.scene.changes()
        assert record.status is ChangeStatus.APPLYING
        assert record.base_version_id is None
        assert record.target_fingerprint == INVENTORY_SCHEMA.fingerprint()

    def test_targets_the_schema_the_catalog_table_was_created_with(self) -> None:
        self.scene.commit(INVENTORY_WITH_REGION)

        (record,) = self.scene.changes()
        table = self.scene.table()
        assert table is not None
        assert table.schema == INVENTORY_SCHEMA
        assert record.target_fingerprint == table.schema.fingerprint()

    def test_carries_its_target_before_the_table_is_created(self) -> None:
        self.scene.crash_at(BEFORE_CREATION, INVENTORY_SCHEMA)

        (record,) = self.scene.changes()
        assert self.scene.table() is None
        assert record.base_version_id is None
        assert record.target_fingerprint == INVENTORY_SCHEMA.fingerprint()


class TestEvolutionBaseAndTarget:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.before = self.scene.create_table(INVENTORY_SCHEMA)

    def test_records_the_version_it_was_decided_against_and_the_merged_schema(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        (record,) = self.scene.changes()
        assert self.before.version_id is not None
        assert record.base_version_id == self.before.version_id
        assert record.target_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()

    def test_targets_the_merged_schema_the_catalog_receives(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(INVENTORY_WITH_QUANTITY)

        scene.commit(INVENTORY_WITH_PRICE)

        (record,) = scene.changes()
        table = scene.table()
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY_AND_PRICE
        assert record.target_fingerprint == table.schema.fingerprint()
        assert record.target_fingerprint != INVENTORY_WITH_PRICE.fingerprint()

    def test_records_the_new_version_for_a_later_evolution(self) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(first)

        self.scene.commit(INVENTORY_WITH_QUANTITY_AND_PRICE)

        later = self.scene.changes(ChangeStatus.APPLYING)
        assert first.table is not None
        assert first.table.version_id != self.before.version_id
        assert [record.base_version_id for record in later] == [first.table.version_id]
        assert [record.target_fingerprint for record in later] == [
            INVENTORY_WITH_QUANTITY_AND_PRICE.fingerprint()
        ]

    def test_carries_its_base_and_target_before_the_catalog_is_written(self) -> None:
        self.scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)

        (record,) = self.scene.changes()
        assert self.scene.table() == self.before
        assert record.base_version_id == self.before.version_id
        assert record.target_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()

    def test_records_no_base_when_the_catalog_reports_no_version(self) -> None:
        self.scene.use_catalog(ReportedVersionCatalog(self.scene.lake.catalog, None))

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        (record,) = self.scene.changes()
        assert result.decision is CommitDecision.EVOLVED
        assert record.base_version_id is None
        assert record.target_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()


class TestProposalAndQuarantineRecords:
    @pytest.mark.parametrize(
        ("policy", "status"),
        [
            pytest.param(MANUAL, ChangeStatus.PROPOSED, id="proposed"),
            pytest.param(STRICT, ChangeStatus.QUARANTINED, id="quarantined"),
        ],
    )
    def test_carry_neither_a_base_nor_a_target(
        self, policy: EvolutionPolicy, status: ChangeStatus
    ) -> None:
        scene = Scene(policy)
        scene.create_table(INVENTORY_SCHEMA)

        scene.commit(INVENTORY_WITH_QUANTITY)

        (record,) = scene.changes()
        assert record.status is status
        assert record.base_version_id is None
        assert record.target_fingerprint is None


class TestOneRowPerBootstrap:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)
        self.change_id = self.scene.bootstrap_id(INVENTORY_SCHEMA)

    def test_writes_the_creation_once_after_a_crash_before_the_table_exists(
        self,
    ) -> None:
        self.scene.crash_at(BEFORE_CREATION, INVENTORY_SCHEMA)
        (first,) = self.scene.changes()
        self.scene.lake.clock.advance(LATER)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert self.scene.state.rows(self.scene.ref) == [first]
        assert first.created_at == NOW

    def test_writes_the_creation_once_after_a_crash_after_the_table_exists(
        self,
    ) -> None:
        self.scene.crash_at(AFTER_CREATION, INVENTORY_SCHEMA)
        (first,) = self.scene.changes()
        self.scene.lake.clock.advance(LATER)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert self.scene.state.rows(self.scene.ref) == [first]

    def test_keeps_an_older_applying_creation_as_it_is(self) -> None:
        older = self.scene.bootstrap_record(INVENTORY_SCHEMA, created_at=NOW - EARLIER)
        self.scene.state.seed(older)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(older.id)]
        assert self.scene.state.rows(self.scene.ref) == [older]
        assert self.scene.state.recorded == []

    @pytest.mark.parametrize("status", REOPENABLE_STATUSES)
    def test_reopens_the_row_of_a_creation_recorded_with_another_status(
        self, status: ChangeStatus
    ) -> None:
        settled = self.scene.bootstrap_record(
            INVENTORY_SCHEMA,
            status=status,
            created_at=NOW - EARLIER,
            target=INVENTORY_WITH_PRICE,
        )
        self.scene.state.seed(settled)

        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert self.scene.state.rows(self.scene.ref) == [
            self.scene.bootstrap_record(
                INVENTORY_SCHEMA, created_at=NOW - EARLIER, target=INVENTORY_SCHEMA
            )
        ]


class TestOneRowPerEvolution:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.before = self.scene.create_table(INVENTORY_SCHEMA)
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)

    def snapshot(self) -> InlineSnapshot:
        return InlineSnapshot.of(self.before.snapshot)

    def test_writes_the_evolution_once_after_a_crash_before_the_catalog_update(
        self,
    ) -> None:
        self.scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        (first,) = self.scene.changes()
        self.scene.lake.clock.advance(LATER)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(first.id)]
        assert self.scene.state.rows(self.scene.ref) == [first]
        assert first.created_at == NOW

    def test_writes_the_evolution_once_after_a_crash_after_the_catalog_update(
        self,
    ) -> None:
        self.scene.crash_at(AFTER_UPDATE, INVENTORY_WITH_QUANTITY)
        (first,) = self.scene.changes()
        self.scene.lake.clock.advance(LATER)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.state.rows(self.scene.ref) == [first]

    def test_keeps_an_older_applying_evolution_as_it_is(self) -> None:
        older = self.scene.record(
            self.change_id,
            INVENTORY_WITH_QUANTITY,
            previous_snapshot=self.snapshot(),
            created_at=NOW - EARLIER,
        )
        self.scene.state.seed(older)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.event_ids_of(result) == [self.scene.event_id_of(older.id)]
        assert self.scene.state.rows(self.scene.ref) == [older]
        assert self.scene.state.recorded == []

    @pytest.mark.parametrize("status", REOPENABLE_STATUSES)
    def test_reopens_the_row_of_an_evolution_recorded_with_another_status(
        self, status: ChangeStatus
    ) -> None:
        settled = self.scene.record(
            self.change_id,
            INVENTORY_WITH_QUANTITY,
            status=status,
            changes=(PRICE_ADDED,),
            created_at=NOW - EARLIER,
            base_version_id="0",
            target=INVENTORY_WITH_PRICE,
        )
        self.scene.state.seed(settled)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.state.rows(self.scene.ref) == [
            self.scene.record(
                self.change_id,
                INVENTORY_WITH_QUANTITY,
                changes=(QUANTITY_ADDED,),
                previous_snapshot=self.snapshot(),
                created_at=NOW - EARLIER,
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]


class TestEvolutionReopensTheRowOfAnEarlierDecision:
    @pytest.mark.parametrize(
        ("earlier_policy", "earlier_status"),
        [
            pytest.param(MANUAL, ChangeStatus.PROPOSED, id="proposed"),
            pytest.param(STRICT, ChangeStatus.QUARANTINED, id="quarantined"),
        ],
    )
    def test_applies_on_the_row_a_proposal_or_quarantine_recorded_for_the_same_change(
        self, earlier_policy: EvolutionPolicy, earlier_status: ChangeStatus
    ) -> None:
        scene = Scene(earlier_policy)
        before = scene.create_table(INVENTORY_SCHEMA)
        scene.commit(INVENTORY_WITH_QUANTITY)
        (earlier,) = scene.changes()
        scene.start_new_invocation()
        scene.lake.clock.advance(LATER)

        result = scene.commit(INVENTORY_WITH_QUANTITY, ADDITIVE)
        scene.confirm(result)

        (row,) = scene.changes()
        assert earlier.status is earlier_status
        assert result.decision is CommitDecision.EVOLVED
        assert scene.event_ids_of(result) == [scene.event_id_of(earlier.id)]
        assert row.id == earlier.id
        assert row.status is ChangeStatus.APPLIED
        assert row.created_at == earlier.created_at
        assert row.previous_snapshot == InlineSnapshot.of(before.snapshot)
        assert row.base_version_id == before.version_id
        assert row.target_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()
