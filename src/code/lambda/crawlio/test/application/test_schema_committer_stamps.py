import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.catalog import CHANGE_ID_PARAMETER
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    STRICT,
    Lake,
    table_contract,
)
from .ingest_fixtures import (
    CONTRACT,
    QUANTITY_FILE,
    TABLE_REF,
    VALUES,
    active_lake,
    ingest_service,
    put_rows,
)
from .landing_fixtures import EARLIER_STAMP, creating, landed_table
from .schema_committer_fixtures import (
    ID_AS_TEXT,
    POLICIES,
    REGION_SCHEMA,
    ConflictingCatalog,
    RivalWinsCatalog,
    Scene,
    change_id_for,
    change_ids_of,
)

BOOTSTRAP_CONTRACT = table_contract(evolution=ADDITIVE_BOOTSTRAP)
INVENTORY_WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)
EARLIER_STAMPED = {CHANGE_ID_PARAMETER: EARLIER_STAMP}
NOTHING_WRITTEN = [
    pytest.param(
        STRICT,
        INVENTORY_WITH_QUANTITY,
        CommitDecision.QUARANTINED,
        id="quarantined-by-a-strict-policy",
    ),
    pytest.param(
        MANUAL, ID_AS_TEXT, CommitDecision.QUARANTINED, id="quarantined-type-conflict"
    ),
    pytest.param(
        MANUAL,
        INVENTORY_WITH_QUANTITY,
        CommitDecision.PROPOSED,
        id="proposed-for-approval",
    ),
]


class TestBootstrapStampsTheCreatedTable:
    def setup_method(self) -> None:
        self.scene = Scene(BOOTSTRAP_CONTRACT)

    def test_an_ingest_commit_stamps_the_table_with_the_bootstrap_change_id(
        self,
    ) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        [record] = self.scene.changes()
        table = landed_table(self.scene)
        assert result.decision is CommitDecision.CREATED
        assert record.id == self.scene.bootstrap_id(INVENTORY_SCHEMA)
        assert table.change_id == record.id
        assert table.version_id == "1"

    def test_the_returned_table_carries_the_stamp_too(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result.table is not None
        assert result.table.change_id == self.scene.bootstrap_id(INVENTORY_SCHEMA)

    def test_keeps_the_stamp_when_the_creation_is_confirmed_as_delivered(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        self.scene.confirm(result)

        [record] = self.scene.changes()
        assert record.status is ChangeStatus.APPLIED
        assert landed_table(self.scene).change_id == record.id

    def test_a_refresh_stamps_the_table_with_the_id_of_its_own_bootstrap_record(
        self,
    ) -> None:
        result = self.scene.committer.refresh(
            self.scene.contract,
            INVENTORY_SCHEMA,
            self.scene.sample,
            creating(INVENTORY_SCHEMA),
        )

        [record] = self.scene.changes()
        table = landed_table(self.scene)
        assert result.decision is CommitDecision.CREATED
        assert change_ids_of(result) == [record.id]
        assert table.change_id == record.id
        assert table.version_id == "1"


class TestEvolutionStampsTheTable:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()

    def test_an_ingest_commit_stamps_the_table_with_the_applying_change_id(
        self,
    ) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        [record] = self.scene.changes()
        table = landed_table(self.scene)
        assert result.decision is CommitDecision.EVOLVED
        assert record.status is ChangeStatus.APPLYING
        assert record.id == self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)
        assert table.change_id == record.id
        assert table.version_id == "2"

    def test_keeps_the_stamp_when_the_change_turns_applied(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        self.scene.confirm(result)

        [record] = self.scene.changes()
        assert record.status is ChangeStatus.APPLIED
        assert landed_table(self.scene).change_id == record.id

    def test_a_refresh_stamps_the_table_with_the_applying_change_id(self) -> None:
        result = self.scene.committer.refresh(
            self.scene.contract, INVENTORY_WITH_QUANTITY, self.scene.sample
        )

        [record] = self.scene.changes()
        table = landed_table(self.scene)
        assert result.decision is CommitDecision.EVOLVED
        assert change_ids_of(result) == [record.id]
        assert table.change_id == record.id
        assert table.version_id == "2"

    def test_a_refresh_stamps_the_table_once_the_change_turns_applied(self) -> None:
        result = self.scene.committer.refresh(
            self.scene.contract, INVENTORY_WITH_QUANTITY, self.scene.sample
        )

        self.scene.confirm(result)

        [record] = self.scene.changes()
        assert record.status is ChangeStatus.APPLIED
        assert landed_table(self.scene).change_id == record.id

    def test_replaces_a_stamp_left_by_an_earlier_write(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table(parameters=EARLIER_STAMPED)

        scene.commit(INVENTORY_WITH_QUANTITY)

        [record] = scene.changes()
        assert landed_table(scene).change_id == record.id

    def test_each_evolution_restamps_the_table_with_the_newer_change(self) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(first)
        first_stamp = landed_table(self.scene).change_id

        second = self.scene.commit(INVENTORY_WITH_QUANTITY_AND_PRICE)

        [second_id] = change_ids_of(second)
        assert first_stamp == change_ids_of(first)[0]
        assert second_id != first_stamp
        assert landed_table(self.scene).change_id == second_id
        assert landed_table(self.scene).version_id == "3"

    def test_a_bootstrapped_table_is_restamped_by_its_first_evolution(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        created = scene.commit(INVENTORY_SCHEMA)
        scene.confirm(created)

        evolved = scene.commit(INVENTORY_WITH_QUANTITY)

        [evolution_id] = change_ids_of(evolved)
        assert change_ids_of(created) == [scene.bootstrap_id(INVENTORY_SCHEMA)]
        assert landed_table(scene).change_id == evolution_id


class TestIngestServiceStampsTheTable:
    def test_a_bootstrapping_ingest_stamps_the_created_table(self) -> None:
        lake = Lake.create()
        version = put_rows(lake, BOOTSTRAP_CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, BOOTSTRAP_CONTRACT).handle_batch([event])

        [record] = lake.state.changes(TABLE_REF)
        table = lake.table(BOOTSTRAP_CONTRACT)
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert record.status is ChangeStatus.APPLIED
        assert table is not None
        assert table.change_id == record.id

    def test_an_evolving_ingest_stamps_the_evolved_table(self) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        [record] = lake.state.changes(TABLE_REF)
        table = lake.table(CONTRACT)
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert record.status is ChangeStatus.APPLIED
        assert table is not None
        assert table.change_id == record.id


class TestRetriedWritesStampTheChangeThatLands:
    def test_an_update_that_conflicts_once_lands_with_the_change_id(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        scene.lake.catalog.fail_next_update_with_conflict()

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        [record] = scene.changes()
        assert result.decision is CommitDecision.EVOLVED
        assert record.id == scene.change_id(INVENTORY_WITH_QUANTITY, before)
        assert landed_table(scene).change_id == record.id

    def test_a_rival_write_makes_the_retry_stamp_the_newer_change_id(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()
        scene.use_catalog(RivalWinsCatalog(scene.lake.catalog, REGION_SCHEMA))
        abandoned_id = scene.change_id(INVENTORY_WITH_QUANTITY, before)
        landed_id = change_id_for(scene.ref, INVENTORY_WITH_QUANTITY, "2")

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        statuses = {record.id: record.status for record in scene.changes()}
        assert result.decision is CommitDecision.EVOLVED
        assert statuses == {
            abandoned_id: ChangeStatus.SUPERSEDED,
            landed_id: ChangeStatus.APPLYING,
        }
        assert landed_table(scene).change_id == landed_id

    def test_a_creation_that_gave_up_on_conflicts_stamps_the_bootstrap_when_it_lands(
        self,
    ) -> None:
        scene = Scene(BOOTSTRAP_CONTRACT)
        catalog = ConflictingCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)
        gave_up = scene.commit(INVENTORY_SCHEMA)
        catalog.is_conflicting = False

        landed = scene.commit(INVENTORY_SCHEMA)

        [record] = scene.changes()
        assert gave_up.decision is CommitDecision.CONFLICTED
        assert landed.decision is CommitDecision.CREATED
        assert record.id == scene.bootstrap_id(INVENTORY_SCHEMA)
        assert landed_table(scene).change_id == record.id

    def test_an_evolution_that_gave_up_on_conflicts_stamps_the_change_when_it_lands(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table(parameters=EARLIER_STAMPED)
        catalog = ConflictingCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)
        gave_up = scene.commit(INVENTORY_WITH_QUANTITY)
        stamp_while_conflicting = landed_table(scene).change_id
        catalog.is_conflicting = False

        landed = scene.commit(INVENTORY_WITH_QUANTITY)

        [record] = scene.changes()
        assert gave_up.decision is CommitDecision.CONFLICTED
        assert stamp_while_conflicting == EARLIER_STAMP
        assert landed.decision is CommitDecision.EVOLVED
        assert landed_table(scene).change_id == record.id


class TestNothingWrittenKeepsTheStamp:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_an_unchanged_schema_keeps_the_stamp_of_the_last_write(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        scene.create_table(parameters=EARLIER_STAMPED)
        before = landed_table(scene)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED
        assert landed_table(scene) == before
        assert landed_table(scene).change_id == EARLIER_STAMP

    def test_an_unchanged_schema_keeps_the_stamp_of_a_crawlio_creation(self) -> None:
        scene = Scene(BOOTSTRAP_CONTRACT)
        scene.confirm(scene.commit(INVENTORY_SCHEMA))

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED
        assert landed_table(scene).change_id == scene.bootstrap_id(INVENTORY_SCHEMA)
        assert landed_table(scene).version_id == "1"

    def test_an_unchanged_schema_leaves_an_unstamped_table_unstamped(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED
        assert landed_table(scene).change_id is None

    @pytest.mark.parametrize(("policy", "observed", "decision"), NOTHING_WRITTEN)
    def test_a_decision_that_leaves_the_catalog_alone_keeps_the_stamp(
        self, policy: EvolutionPolicy, observed: Schema, decision: CommitDecision
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        scene.create_table(parameters=EARLIER_STAMPED)
        before = landed_table(scene)

        result = scene.commit(observed)

        assert result.decision is decision
        assert landed_table(scene) == before
        assert landed_table(scene).change_id == EARLIER_STAMP
