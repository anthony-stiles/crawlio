import pytest
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    change_id,
)
from crawlio.domain.events import SchemaChanged
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.schema import Schema

from .application_fixtures import (
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    MANUAL,
    NOW,
)
from .empty_evidence_fixtures import (
    EMPTY_EVIDENCE,
    INVENTORY_FILE,
    INVENTORY_WITH_REGION,
    NO_COLUMNS,
    OTHER_REGION_VALUES,
    POLICIES,
    POLICIES_WITHOUT_BOOTSTRAP,
    QUANTITY_FILE,
    Scene,
)

FOREIGN_DEPLOYMENT = "other-prod"


class TestEmptyEvidenceOnAnExistingTable:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", EMPTY_EVIDENCE)
    def test_leaves_the_table_unchanged_under_every_policy(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)
        before = scene.create_table()
        sample = scene.put("part-0.parquet")

        result = scene.commit(observed, sample)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.table() == before
        assert scene.changes() == []

    @pytest.mark.parametrize("policy", POLICIES)
    def test_leaves_the_table_unchanged_on_every_repeat(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(policy)
        before = scene.create_table()
        sample = scene.put("part-0.parquet")

        first = scene.commit(NO_COLUMNS, sample)
        second = scene.commit(NO_COLUMNS, sample)

        assert first == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert second == first
        assert scene.changes() == []

    def test_does_not_adopt_a_table_owned_by_another_deployment(self) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        before = scene.create_table(owner=FOREIGN_DEPLOYMENT)
        sample = scene.put("part-0.parquet")

        result = scene.commit(NO_COLUMNS, sample)

        assert result == SchemaCommit(CommitDecision.NOT_OWNED, before)
        assert scene.changes() == []


class TestEmptyEvidenceOnAMissingTable:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", EMPTY_EVIDENCE)
    def test_announces_the_missing_table_and_never_creates_it(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)
        sample = scene.put("part-0.parquet")

        result = scene.commit(observed, sample)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(sample),)
        )
        assert scene.table() is None
        assert scene.changes() == []
        assert not scene.remembers(observed)

    def test_registers_the_same_evidence_once_the_table_exists(self) -> None:
        scene = Scene(MANUAL)
        sample = scene.put("part-0.parquet")
        missing = scene.commit(NO_COLUMNS, sample)
        created = scene.create_table()
        scene.tables.clear()

        found = scene.commit(NO_COLUMNS, sample)

        assert missing == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(sample),)
        )
        assert found == SchemaCommit(CommitDecision.UNCHANGED, created)


class TestAnnouncedMissingTable:
    @pytest.mark.parametrize("policy", POLICIES_WITHOUT_BOOTSTRAP)
    def test_announces_a_missing_table_when_the_policy_does_not_bootstrap(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(policy)
        sample = scene.put("part-0.parquet")

        result = scene.commit(INVENTORY_SCHEMA, sample)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(sample),)
        )
        assert scene.table() is None
        assert scene.changes() == []
        assert not scene.remembers(INVENTORY_SCHEMA)

    def test_announces_the_sample_of_each_commit_for_the_same_schema(self) -> None:
        scene = Scene(MANUAL)
        first_sample = scene.put("part-0.parquet")
        second_sample = scene.put("part-1.parquet", values=OTHER_REGION_VALUES)

        first = scene.commit(INVENTORY_SCHEMA, first_sample)
        second = scene.commit(INVENTORY_SCHEMA, second_sample)

        assert first.events == (scene.announcement_for(first_sample),)
        assert second.events == (scene.announcement_for(second_sample),)
        assert first.events[0].event_id != second.events[0].event_id

    def test_announces_a_rewritten_object_as_a_new_sample(self) -> None:
        scene = Scene(MANUAL)
        original = scene.put("part-0.parquet", INVENTORY_FILE)
        first = scene.commit(INVENTORY_SCHEMA, original)
        rewritten = scene.put("part-0.parquet", QUANTITY_FILE)

        second = scene.commit(INVENTORY_SCHEMA, rewritten)

        assert second.events == (scene.announcement_for(rewritten),)
        assert first.events[0].event_id != second.events[0].event_id

    def test_announces_the_same_sample_again_with_the_same_event_id(self) -> None:
        scene = Scene(MANUAL)
        sample = scene.put("part-0.parquet")

        first = scene.commit(INVENTORY_SCHEMA, sample)
        second = scene.commit(INVENTORY_SCHEMA, sample)

        assert second == first
        assert first.events == (scene.announcement_for(sample),)

    def test_announces_every_observed_schema_for_the_same_sample_alike(self) -> None:
        scene = Scene(MANUAL)
        sample = scene.put("part-0.parquet")

        first = scene.commit(INVENTORY_SCHEMA, sample)
        second = scene.commit(INVENTORY_WITH_REGION, sample)

        assert first.events == (scene.announcement_for(sample),)
        assert second.events == first.events

    def test_still_creates_the_table_with_the_bootstrap_event_when_bootstrapping(
        self,
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        sample = scene.put("part-0.parquet")
        fingerprint = INVENTORY_SCHEMA.fingerprint()
        bootstrap = SchemaChanged.bootstrap(
            scene.ref,
            change_id(scene.ref, fingerprint, None),
            INVENTORY_SCHEMA,
            fingerprint,
            NOW,
        )

        result = scene.commit(INVENTORY_SCHEMA, sample)

        assert result.decision is CommitDecision.CREATED
        assert result.events == (bootstrap,)
        assert result.table == scene.table()
        assert result.table is not None
        assert result.table.schema == INVENTORY_SCHEMA
