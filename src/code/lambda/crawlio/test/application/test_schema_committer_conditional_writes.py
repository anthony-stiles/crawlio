from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import EvolutionPolicy, EvolutionPreset
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    STRICT,
    table_contract,
)
from .schema_committer_fixtures import (
    QUANTITY_ADDED,
    DelegatingCatalog,
    RecordingStateStore,
    Scene,
)

AUTO = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
RECORDED_EARLIER = NOW - timedelta(hours=2)
INT_ID_SCHEMA = Schema((Column.of("id", "int"), Column.of("name", "string")))
INVENTORY_WITH_PRICE = INVENTORY_SCHEMA.with_columns((Column.of("price", "double"),))
OPERATOR_STATUSES = [ChangeStatus.APPROVED, ChangeStatus.REJECTED]
NOT_APPLYING_STATUSES = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status is not ChangeStatus.APPLYING
]
ATTEMPT_LIMITS = [1, 2, 3]


class RivalLandsFirstStateStore(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self._rivals: dict[tuple[TableRef, str], ChangeRecord] = {}

    def let_rival_land_first(self, rival: ChangeRecord) -> None:
        self._rivals[(rival.table, rival.id)] = rival

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        found = super().find_change(ref, change_id)
        self._land_rival(ref, change_id)

        return found

    def add_change(self, change: ChangeRecord) -> bool:
        self._land_rival(change.table, change.id)

        return super().add_change(change)

    def _land_rival(self, ref: TableRef, change_id: str) -> None:
        rival = self._rivals.pop((ref, change_id), None)
        if rival is not None:
            self.record_change(rival)


class StaleReadsStateStore(InMemoryStateStore):
    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        return None


class StoreScene(Scene):
    def __init__(self, contract: TableContract, store: InMemoryStateStore) -> None:
        super().__init__(contract)
        self.lake.state = store
        self.state = RecordingStateStore(store)
        self.start_new_invocation()

    def evolution_record(
        self, before: CatalogTable, status: ChangeStatus = ChangeStatus.APPLYING
    ) -> ChangeRecord:
        return replace(
            self.record(
                self.change_id(INVENTORY_WITH_QUANTITY, before),
                status,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(before.snapshot),
                base_version_id=before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            ),
            created_at=RECORDED_EARLIER,
        )

    def creation_record(
        self, status: ChangeStatus = ChangeStatus.APPLYING
    ) -> ChangeRecord:
        return replace(
            self.bootstrap_record(INVENTORY_SCHEMA, status),
            created_at=RECORDED_EARLIER,
        )

    def move_table_to(self, schema: Schema) -> CatalogTable:
        table = self.lake.catalog.get_table(self.ref)
        assert table is not None
        self.lake.catalog.update_schema(table, schema)
        moved = self.table()
        assert moved is not None

        return moved


class TestNewWriteAheadRecord:
    def test_looks_the_creation_up_then_writes_it_conditionally(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

        scene.commit(INVENTORY_SCHEMA)

        assert scene.state.calls == ["find_change", "add_change", "remember_schema"]

    def test_looks_the_evolution_up_then_writes_it_conditionally(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table(INVENTORY_SCHEMA)

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.calls == ["find_change", "add_change", "remember_schema"]


class TestCreationOverlappingAFinishedCreation:
    def setup_method(self) -> None:
        self.store = RivalLandsFirstStateStore()
        self.scene = StoreScene(
            table_contract(evolution=ADDITIVE_BOOTSTRAP), self.store
        )
        self.catalog = DelegatingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)
        self.settled = self.scene.creation_record(ChangeStatus.APPLIED)
        self.store.let_rival_land_first(self.settled)
        self.scene.tables.get(self.scene.ref)
        self.existing = self.scene.create_table(INVENTORY_SCHEMA)

    def test_settles_on_the_table_the_other_worker_created(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, self.existing)
        assert self.catalog.create_attempts == 0

    def test_never_turns_the_applied_record_back_to_applying(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        assert self.scene.changes() == [self.settled]

    def test_makes_one_conditional_write_and_no_overwrite(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        assert self.scene.state.writes == ["add_change"]


class TestCreationOverlappingAnInterruptedCreation:
    def setup_method(self) -> None:
        self.store = RivalLandsFirstStateStore()
        self.scene = StoreScene(
            table_contract(evolution=ADDITIVE_BOOTSTRAP), self.store
        )
        self.catalog = DelegatingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)
        self.interrupted = self.scene.creation_record(ChangeStatus.APPLYING)
        self.store.let_rival_land_first(self.interrupted)

    def test_creates_the_table_once_for_the_record_that_now_exists(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
        assert self.catalog.create_attempts == 1

    def test_keeps_the_record_of_the_other_worker_in_its_row(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        assert self.scene.changes() == [self.interrupted]

    def test_writes_conditionally_once_and_then_only_remembers_the_schema(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        assert self.scene.state.writes == ["add_change", "remember_schema"]


class TestEvolutionOverlappingAFinishedEvolution:
    def setup_method(self) -> None:
        self.store = RivalLandsFirstStateStore()
        self.scene = StoreScene(table_contract(evolution=ADDITIVE), self.store)
        self.catalog = DelegatingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)
        before = self.scene.create_table(INVENTORY_SCHEMA)
        self.settled = self.scene.evolution_record(before, ChangeStatus.APPLIED)
        self.store.let_rival_land_first(self.settled)
        self.scene.tables.get(self.scene.ref)
        self.moved = self.scene.move_table_to(INVENTORY_WITH_QUANTITY)

    def test_settles_on_the_table_the_other_worker_evolved(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, self.moved)
        assert self.catalog.update_attempts == 0

    def test_never_turns_the_applied_record_back_to_applying(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [self.settled]

    def test_makes_one_conditional_write_and_no_overwrite(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.state.writes == ["add_change"]


class TestEvolutionOverlappingAnInterruptedEvolution:
    def setup_method(self) -> None:
        self.store = RivalLandsFirstStateStore()
        self.scene = StoreScene(table_contract(evolution=ADDITIVE), self.store)
        self.catalog = DelegatingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)
        self.before = self.scene.create_table(INVENTORY_SCHEMA)
        self.interrupted = self.scene.evolution_record(self.before)
        self.store.let_rival_land_first(self.interrupted)

    def test_applies_the_evolution_once_for_the_record_that_now_exists(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    self.interrupted.id,
                    (QUANTITY_ADDED,),
                    INVENTORY_SCHEMA,
                    INVENTORY_WITH_QUANTITY,
                ),
            ),
        )
        assert self.catalog.update_attempts == 1

    def test_keeps_the_record_of_the_other_worker_in_its_row(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [self.interrupted]

    def test_writes_conditionally_once_and_then_only_remembers_the_schema(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.state.writes == ["add_change", "remember_schema"]


class TestWriteAheadThatKeepsLosingTheRace:
    @pytest.mark.parametrize("max_attempts", ATTEMPT_LIMITS)
    def test_gives_up_on_a_creation_after_the_allowed_attempts(
        self, max_attempts: int
    ) -> None:
        scene = StoreScene(
            table_contract(evolution=ADDITIVE_BOOTSTRAP), StaleReadsStateStore()
        )
        catalog = DelegatingCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)
        scene.allow_attempts(max_attempts)
        rival = scene.creation_record()
        scene.lake.state.record_change(rival)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.CONFLICTED, None)
        assert scene.state.calls.count("add_change") == max_attempts
        assert scene.state.writes == ["add_change"] * max_attempts
        assert scene.changes() == [rival]
        assert catalog.create_attempts == 0

    @pytest.mark.parametrize("max_attempts", ATTEMPT_LIMITS)
    def test_gives_up_on_an_evolution_after_the_allowed_attempts(
        self, max_attempts: int
    ) -> None:
        scene = StoreScene(table_contract(evolution=ADDITIVE), StaleReadsStateStore())
        catalog = DelegatingCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)
        scene.allow_attempts(max_attempts)
        before = scene.create_table(INVENTORY_SCHEMA)
        rival = scene.evolution_record(before)
        scene.lake.state.record_change(rival)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.CONFLICTED, before)
        assert scene.state.writes == ["add_change"] * max_attempts
        assert scene.changes() == [rival]
        assert catalog.update_attempts == 0

    def test_tries_the_conditional_write_three_times_by_default(self) -> None:
        scene = StoreScene(
            table_contract(evolution=ADDITIVE_BOOTSTRAP), StaleReadsStateStore()
        )
        scene.lake.state.record_change(scene.creation_record())

        scene.commit(INVENTORY_SCHEMA)

        assert scene.state.writes == ["add_change"] * 3


class TestQuarantineAndProposalRecords:
    def test_records_a_quarantine_with_one_conditional_write_and_no_lookup(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=STRICT))
        scene.create_table(INVENTORY_SCHEMA)

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.writes == ["add_change"]
        assert "find_change" not in scene.state.calls

    def test_records_a_proposal_with_one_conditional_write_and_no_lookup(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        scene.create_table(INVENTORY_SCHEMA)

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.writes == ["add_change"]
        assert "find_change" not in scene.state.calls

    def test_records_a_proposal_next_to_an_evolution_without_a_second_lookup(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=AUTO))
        scene.create_table(INT_ID_SCHEMA)

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.writes == ["add_change", "remember_schema", "add_change"]
        assert scene.state.calls.count("find_change") == 1

    @pytest.mark.parametrize("status", OPERATOR_STATUSES)
    def test_keeps_a_decision_that_landed_before_the_quarantine_was_written(
        self, status: ChangeStatus
    ) -> None:
        store = RivalLandsFirstStateStore()
        scene = StoreScene(table_contract(evolution=STRICT), store)
        before = scene.create_table(INVENTORY_SCHEMA)
        decided = scene.record(
            scene.change_id(INVENTORY_WITH_QUANTITY, before),
            status,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
        )
        store.let_rival_land_first(decided)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.QUARANTINED,
            before,
            (scene.quarantine(decided.id, (QUANTITY_ADDED,)),),
        )
        assert scene.changes() == [decided]

    @pytest.mark.parametrize("status", OPERATOR_STATUSES)
    def test_keeps_a_decision_that_landed_before_the_proposal_was_written(
        self, status: ChangeStatus
    ) -> None:
        store = RivalLandsFirstStateStore()
        scene = StoreScene(table_contract(evolution=MANUAL), store)
        before = scene.create_table(INVENTORY_SCHEMA)
        decided = scene.record(
            scene.change_id(INVENTORY_WITH_QUANTITY, before),
            status,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
        )
        store.let_rival_land_first(decided)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.PROPOSED,
            before,
            (scene.proposal(decided.id, (QUANTITY_ADDED,)),),
        )
        assert scene.changes() == [decided]


class TestReopeningARecordStaysUnconditional:
    @pytest.mark.parametrize("status", NOT_APPLYING_STATUSES)
    def test_reopens_a_creation_record_in_its_row_with_record_change(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        scene.lake.state.record_change(scene.bootstrap_record(INVENTORY_SCHEMA, status))

        scene.commit(INVENTORY_SCHEMA)

        assert scene.state.writes == ["record_change", "remember_schema"]

    @pytest.mark.parametrize("status", NOT_APPLYING_STATUSES)
    def test_reopens_an_evolution_record_in_its_row_with_record_change(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table(INVENTORY_SCHEMA)
        scene.lake.state.record_change(
            scene.record(
                scene.change_id(INVENTORY_WITH_QUANTITY, before),
                status,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(before.snapshot),
                base_version_id=before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        )

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.writes == ["record_change", "remember_schema"]

    def test_replaces_a_superseded_applying_record_in_its_row_with_record_change(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table(INVENTORY_SCHEMA)
        scene.lake.state.record_change(
            scene.record(
                scene.change_id(INVENTORY_WITH_QUANTITY, before),
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(before.snapshot),
                base_version_id=before.version_id,
                target=INVENTORY_WITH_PRICE,
            )
        )

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.writes == ["record_change", "remember_schema"]
