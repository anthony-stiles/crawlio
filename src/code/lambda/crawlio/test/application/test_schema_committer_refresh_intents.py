import pytest
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.events import SchemaChangeCause, SchemaChanged
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .refresh_fixtures import (
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
)
from .schema_committer_fixtures import (
    CrashingCatalog,
    RivalWinsCatalog,
    Scene,
    SimulatedCrash,
    change_ids_of,
)

EMPTY_EVIDENCE = Schema(())
ADDITIVE_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)


def refresh(scene: Scene, evidence: Schema = INVENTORY_WITH_QUANTITY) -> SchemaCommit:
    return scene.committer.refresh(scene.contract, evidence, scene.sample)


def crash_refresh(
    scene: Scene, evidence: Schema, *, writes_before_crashing: bool
) -> None:
    scene.use_catalog(CrashingCatalog(scene.lake.catalog, writes_before_crashing))
    with pytest.raises(SimulatedCrash):
        refresh(scene, evidence)
    scene.use_catalog(scene.lake.catalog)


def schema_of(scene: Scene) -> Schema:
    table = scene.table()
    assert table is not None

    return table.schema


def schema_changed_in(result: SchemaCommit) -> SchemaChanged:
    [event] = result.events
    assert isinstance(event, SchemaChanged)

    return event


def schema_changes_in(*results: SchemaCommit) -> list[SchemaChanged]:
    return [
        event
        for result in results
        for event in result.events
        if isinstance(event, SchemaChanged)
    ]


def statuses_of(scene: Scene) -> dict[str, ChangeStatus]:
    return {change.id: change.status for change in scene.changes()}


def only_change(scene: Scene) -> ChangeRecord:
    [change] = scene.changes()

    return change


class TestRefreshMergesItsEvidenceWithTheTableItReads:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_STRICT_ON_MISSING))
        self.scene.create_table(INVENTORY_WITH_QUANTITY)

    def test_leaves_the_table_unchanged_when_the_evidence_lacks_a_table_column(
        self,
    ) -> None:
        result = refresh(self.scene, INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY
        assert self.scene.changes() == []

    def test_never_evolves_on_empty_evidence(self) -> None:
        result = refresh(self.scene, EMPTY_EVIDENCE)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY
        assert self.scene.changes() == []

    def test_adds_only_the_evidence_columns_the_table_lacks(self) -> None:
        result = refresh(self.scene, INVENTORY_WITH_PRICE)

        assert result.decision is CommitDecision.EVOLVED
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY_AND_PRICE


class TestRefreshNeverEvolvesOnEmptyEvidence:
    def test_leaves_the_table_unchanged_under_an_additive_policy(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table(INVENTORY_WITH_QUANTITY)

        result = refresh(scene, EMPTY_EVIDENCE)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert schema_of(scene) == INVENTORY_WITH_QUANTITY


class TestRefreshMergesAgainstTheTableOnEveryRetry:
    def test_keeps_the_column_a_rival_added_while_adding_the_evidence_column(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_STRICT_ON_MISSING))
        scene.create_table()
        scene.use_catalog(RivalWinsCatalog(scene.lake.catalog, INVENTORY_WITH_QUANTITY))

        result = refresh(scene, INVENTORY_WITH_PRICE)

        assert result.decision is CommitDecision.EVOLVED
        assert schema_of(scene) == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_keeps_the_column_a_rival_added_under_an_additive_policy(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.use_catalog(RivalWinsCatalog(scene.lake.catalog, INVENTORY_WITH_QUANTITY))

        result = refresh(scene, INVENTORY_WITH_PRICE)

        assert result.decision is CommitDecision.EVOLVED
        assert schema_of(scene) == INVENTORY_WITH_QUANTITY_AND_PRICE


class TestRefreshIdentifiesItselfByItsEvidence:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()

    def test_records_the_evidence_it_was_given_as_the_observed_schema(self) -> None:
        refresh(self.scene, INVENTORY_WITH_PRICE)

        assert (
            only_change(self.scene).observed_fingerprint
            == INVENTORY_WITH_PRICE.fingerprint()
        )

    def test_resumes_the_interrupted_refresh_after_the_table_moved_on(self) -> None:
        crash_refresh(self.scene, INVENTORY_WITH_PRICE, writes_before_crashing=True)
        interrupted = only_change(self.scene)
        self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.start_new_invocation()

        result = refresh(self.scene, INVENTORY_WITH_PRICE)

        assert result.decision is CommitDecision.EVOLVED
        assert change_ids_of(result) == [interrupted.id]
        assert schema_changed_in(result).cause is SchemaChangeCause.REFRESH
        self.scene.confirm(result)
        assert statuses_of(self.scene)[interrupted.id] is ChangeStatus.APPLIED


class TestRefreshLeavesAnInterruptedIngestForIngest:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        self.scene.crash_during_update(
            INVENTORY_WITH_QUANTITY, writes_before_crashing=True
        )
        self.interrupted = only_change(self.scene)

    def test_starts_with_the_ingest_write_landed_and_its_change_applying(self) -> None:
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY
        assert self.interrupted.status is ChangeStatus.APPLYING
        assert (
            self.interrupted.observed_fingerprint
            == INVENTORY_WITH_QUANTITY.fingerprint()
        )

    def test_reports_the_table_unchanged_and_announces_nothing(self) -> None:
        result = refresh(self.scene)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()

    def test_leaves_the_ingest_change_applying(self) -> None:
        refresh(self.scene)
        refresh(self.scene)

        assert statuses_of(self.scene) == {self.interrupted.id: ChangeStatus.APPLYING}

    def test_lets_the_ingest_retry_finish_its_own_change_under_the_ingest_cause(
        self,
    ) -> None:
        refresh(self.scene)
        self.scene.start_new_invocation()

        resumed = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert resumed.decision is CommitDecision.EVOLVED
        assert change_ids_of(resumed) == [self.interrupted.id]
        assert schema_changed_in(resumed).cause is SchemaChangeCause.INGEST
        self.scene.confirm(resumed)
        assert statuses_of(self.scene) == {self.interrupted.id: ChangeStatus.APPLIED}

    def test_evolves_under_its_own_identity_when_the_ingest_write_never_landed(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.crash_during_update(INVENTORY_WITH_QUANTITY, writes_before_crashing=False)
        interrupted = only_change(scene)

        result = refresh(scene)

        assert result.decision is CommitDecision.EVOLVED
        assert schema_changed_in(result).cause is SchemaChangeCause.REFRESH
        assert change_ids_of(result) != [interrupted.id]
        assert statuses_of(scene)[interrupted.id] is ChangeStatus.APPLYING


class TestIngestLeavesAnInterruptedRefreshForRefresh:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        crash_refresh(self.scene, INVENTORY_WITH_QUANTITY, writes_before_crashing=True)
        self.interrupted = only_change(self.scene)

    def test_starts_with_the_refresh_write_landed_and_its_change_applying(self) -> None:
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY
        assert self.interrupted.status is ChangeStatus.APPLYING

    def test_reports_the_table_unchanged_and_announces_nothing(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()

    def test_still_lets_the_data_register(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision.registers_data is True
        assert result.table == self.scene.table()

    def test_leaves_the_refresh_change_applying(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert statuses_of(self.scene) == {self.interrupted.id: ChangeStatus.APPLYING}

    def test_lets_the_refresh_retry_finish_its_own_change_under_the_refresh_cause(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.start_new_invocation()

        resumed = refresh(self.scene)

        assert resumed.decision is CommitDecision.EVOLVED
        assert change_ids_of(resumed) == [self.interrupted.id]
        assert schema_changed_in(resumed).cause is SchemaChangeCause.REFRESH
        self.scene.confirm(resumed)
        assert statuses_of(self.scene) == {self.interrupted.id: ChangeStatus.APPLIED}

    def test_evolves_under_its_own_identity_when_the_refresh_write_never_landed(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        crash_refresh(scene, INVENTORY_WITH_QUANTITY, writes_before_crashing=False)
        interrupted = only_change(scene)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert schema_changed_in(result).cause is SchemaChangeCause.INGEST
        assert change_ids_of(result) != [interrupted.id]
        assert statuses_of(scene)[interrupted.id] is ChangeStatus.APPLYING


class TestOnlyTheFirstToRetryResumesWhenBothWereInterrupted:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        self.scene.crash_during_update(
            INVENTORY_WITH_QUANTITY, writes_before_crashing=False
        )
        [self.ingest_change] = self.scene.changes()
        crash_refresh(self.scene, INVENTORY_WITH_QUANTITY, writes_before_crashing=True)
        [self.refresh_change] = [
            change
            for change in self.scene.changes()
            if change.id != self.ingest_change.id
        ]
        self.scene.start_new_invocation()

    def test_starts_with_two_applying_changes_for_the_same_evidence(self) -> None:
        assert statuses_of(self.scene) == {
            self.ingest_change.id: ChangeStatus.APPLYING,
            self.refresh_change.id: ChangeStatus.APPLYING,
        }
        assert (
            self.ingest_change.observed_fingerprint
            == self.refresh_change.observed_fingerprint
        )

    def test_resumes_the_ingest_change_when_ingest_retries_first(self) -> None:
        resumed = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert change_ids_of(resumed) == [self.ingest_change.id]
        assert schema_changed_in(resumed).cause is SchemaChangeCause.INGEST

    def test_resumes_the_refresh_change_when_refresh_retries_first(self) -> None:
        resumed = refresh(self.scene)

        assert change_ids_of(resumed) == [self.refresh_change.id]
        assert schema_changed_in(resumed).cause is SchemaChangeCause.REFRESH

    def test_supersedes_the_refresh_change_when_ingest_retries_before_refresh(
        self,
    ) -> None:
        ingest_retry = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(ingest_retry)
        self.scene.start_new_invocation()

        refresh(self.scene)

        assert statuses_of(self.scene) == {
            self.ingest_change.id: ChangeStatus.APPLIED,
            self.refresh_change.id: ChangeStatus.SUPERSEDED,
        }

    def test_emits_one_schema_change_of_ingest_when_ingest_retries_before_refresh(
        self,
    ) -> None:
        ingest_retry = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(ingest_retry)
        self.scene.start_new_invocation()

        refresh_retry = refresh(self.scene)

        assert [
            (event.change_id, event.cause)
            for event in schema_changes_in(ingest_retry, refresh_retry)
        ] == [(self.ingest_change.id, SchemaChangeCause.INGEST)]

    def test_supersedes_the_ingest_change_when_refresh_retries_before_ingest(
        self,
    ) -> None:
        refresh_retry = refresh(self.scene)
        self.scene.confirm(refresh_retry)
        self.scene.start_new_invocation()

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert statuses_of(self.scene) == {
            self.ingest_change.id: ChangeStatus.SUPERSEDED,
            self.refresh_change.id: ChangeStatus.APPLIED,
        }

    def test_emits_one_schema_change_of_refresh_when_refresh_retries_before_ingest(
        self,
    ) -> None:
        refresh_retry = refresh(self.scene)
        self.scene.confirm(refresh_retry)
        self.scene.start_new_invocation()

        ingest_retry = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert [
            (event.change_id, event.cause)
            for event in schema_changes_in(refresh_retry, ingest_retry)
        ] == [(self.refresh_change.id, SchemaChangeCause.REFRESH)]
