import pytest
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import TableMode
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    SHADOW_DATABASE,
    STRICT,
    Lake,
    parquet_bytes,
    table_contract,
)
from .schema_committer_fixtures import (
    ID_AS_TEXT,
    PARTITION_VALUES,
    PRICE_SCHEMA,
    REGION_SCHEMA,
    Scene,
    change_id_for,
    change_ids_of,
    schema_changed_event_ids_of,
)

MEMOISED_CASES = [
    pytest.param(MANUAL, INVENTORY_SCHEMA, CommitDecision.UNCHANGED, id="unchanged"),
    pytest.param(
        MANUAL, INVENTORY_WITH_QUANTITY, CommitDecision.PROPOSED, id="proposed"
    ),
    pytest.param(
        STRICT, INVENTORY_WITH_QUANTITY, CommitDecision.QUARANTINED, id="quarantined"
    ),
]


class TestChangeIdentity:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=MANUAL))
        self.before = self.scene.create_table()

    def test_derives_the_same_id_in_a_new_invocation_for_the_same_version(self) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.start_new_invocation()

        second = self.scene.commit(INVENTORY_WITH_QUANTITY)

        expected = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)
        assert change_ids_of(first) == [expected]
        assert change_ids_of(second) == [expected]

    def test_derives_a_new_id_once_the_table_version_changes(self) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.lake.catalog.update_schema(self.before, REGION_SCHEMA)
        self.scene.start_new_invocation()

        second = self.scene.commit(INVENTORY_WITH_QUANTITY)

        new_version = self.scene.table()
        assert new_version is not None
        assert new_version.version_id != self.before.version_id
        assert change_ids_of(second) == [
            self.scene.change_id(INVENTORY_WITH_QUANTITY, new_version)
        ]
        assert change_ids_of(second) != change_ids_of(first)
        assert len(self.scene.changes()) == 2

    def test_derives_different_ids_for_different_observations_of_one_version(
        self,
    ) -> None:
        with_quantity = self.scene.commit(INVENTORY_WITH_QUANTITY)
        with_price = self.scene.commit(PRICE_SCHEMA)

        assert change_ids_of(with_quantity) == [
            self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)
        ]
        assert change_ids_of(with_price) == [
            self.scene.change_id(PRICE_SCHEMA, self.before)
        ]
        assert len(self.scene.changes()) == 2


class TestMemo:
    @pytest.mark.parametrize(("policy", "observed", "decision"), MEMOISED_CASES)
    def test_serves_a_repeated_observation_without_touching_state(
        self, policy: EvolutionPolicy, observed: Schema, decision: CommitDecision
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        scene.create_table()
        first = scene.commit(observed)
        calls_after_first = list(scene.state.calls)

        second = scene.commit(observed)

        assert first.decision is decision
        assert second == first
        assert scene.state.calls == calls_after_first

    def test_repeats_an_unconfirmed_evolution_with_the_same_event_and_no_new_writes(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        first = scene.commit(INVENTORY_WITH_QUANTITY)
        writes_after_first = list(scene.state.writes)

        second = scene.commit(INVENTORY_WITH_QUANTITY)

        assert first.decision is CommitDecision.EVOLVED
        assert second.decision is CommitDecision.EVOLVED
        assert second.table == scene.table()
        assert len(schema_changed_event_ids_of(first)) == 1
        assert schema_changed_event_ids_of(second) == schema_changed_event_ids_of(first)
        assert scene.state.writes == writes_after_first

    def test_does_not_serve_a_confirmed_evolution_again(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        first = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.confirm(first)
        writes_after_confirmation = list(scene.state.writes)

        second = scene.commit(INVENTORY_WITH_QUANTITY)

        assert second == SchemaCommit(CommitDecision.UNCHANGED, scene.table())
        assert scene.state.writes == writes_after_confirmation

    def test_does_not_serve_an_evolution_repeated_before_it_was_confirmed_afterwards(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        first = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.commit(INVENTORY_WITH_QUANTITY)
        scene.confirm(first)

        after = scene.commit(INVENTORY_WITH_QUANTITY)

        assert after == SchemaCommit(CommitDecision.UNCHANGED, scene.table())

    def test_does_not_serve_a_confirmed_creation_again(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        first = scene.commit(INVENTORY_SCHEMA)
        scene.confirm(first)
        writes_after_confirmation = list(scene.state.writes)

        second = scene.commit(INVENTORY_SCHEMA)

        assert first.decision is CommitDecision.CREATED
        assert second == SchemaCommit(CommitDecision.UNCHANGED, scene.table())
        assert scene.state.writes == writes_after_confirmation

    def test_resumes_an_unconfirmed_creation_without_writing_state_again(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        first = scene.commit(INVENTORY_SCHEMA)
        writes_after_first = list(scene.state.writes)

        second = scene.commit(INVENTORY_SCHEMA)

        assert first.decision is CommitDecision.CREATED
        assert second == first
        assert second.events == (scene.bootstrap_event(INVENTORY_SCHEMA),)
        assert scene.state.writes == writes_after_first

    def test_keeps_tables_at_the_same_version_apart(self) -> None:
        lake = Lake.create()
        committer = SchemaCommitter(
            lake.owned, TableCache(lake.owned), lake.state, lake.archive, lake.clock
        )
        contracts = [
            table_contract("inventory", evolution=MANUAL),
            table_contract("rates", evolution=MANUAL),
            table_contract(
                "inventory",
                evolution=MANUAL,
                database=SHADOW_DATABASE,
                mode=TableMode.SHADOW,
            ),
        ]
        results: list[SchemaCommit] = []
        for contract in contracts:
            lake.create_table(contract)
            sample = lake.put_in_partition(
                contract, PARTITION_VALUES, "part-0.parquet", parquet_bytes({"id": [1]})
            )
            results.append(committer.commit(contract, INVENTORY_WITH_QUANTITY, sample))

        refs = [TableRef(contract.database, contract.name) for contract in contracts]
        expected_ids = [
            [change_id_for(ref, INVENTORY_WITH_QUANTITY, "1")] for ref in refs
        ]
        assert [change_ids_of(result) for result in results] == expected_ids
        assert [
            [change.id for change in lake.state.changes(ref)] for ref in refs
        ] == expected_ids

    def test_decides_again_once_the_table_version_changes(self) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        before = scene.create_table()
        first = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.lake.catalog.update_schema(before, INVENTORY_WITH_QUANTITY)
        scene.tables.refresh(scene.ref)

        second = scene.commit(INVENTORY_WITH_QUANTITY)

        assert first.decision is CommitDecision.PROPOSED
        assert second == SchemaCommit(CommitDecision.UNCHANGED, scene.table())

    def test_decides_again_for_a_different_observation_of_the_same_version(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        before = scene.create_table()
        scene.commit(INVENTORY_WITH_QUANTITY)

        second = scene.commit(ID_AS_TEXT)

        assert second.decision is CommitDecision.QUARANTINED
        assert second.table == before

    def test_decides_again_when_a_missing_table_appears(self) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        missing = scene.commit(INVENTORY_SCHEMA)
        created = scene.create_table()
        scene.tables.clear()

        found = scene.commit(INVENTORY_SCHEMA)

        assert missing.decision is CommitDecision.TABLE_MISSING
        assert found == SchemaCommit(CommitDecision.UNCHANGED, created)
