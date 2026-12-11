from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.events import SchemaChangeCause, SchemaChanged, SchemaQuarantined
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    DATABASE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    table_contract,
)
from .schema_committer_fixtures import (
    FOREIGN_DEPLOYMENT,
    ID_AS_TEXT,
    QUANTITY_ADDED,
    CrashingCatalog,
    Scene,
    SimulatedCrash,
    change_ids_of,
)

QUANTITY_FINGERPRINT = INVENTORY_WITH_QUANTITY.fingerprint()
OTHER_FINGERPRINT = INVENTORY_SCHEMA.fingerprint()
OTHER_TABLE = TableRef(DATABASE, "rates")
NON_PROPOSED_STATUSES = [
    status for status in ChangeStatus if status is not ChangeStatus.PROPOSED
]


def refresh(scene: Scene, merged: Schema = INVENTORY_WITH_QUANTITY) -> SchemaCommit:
    return scene.committer.refresh(scene.contract, merged, scene.sample)


def schema_changed_in(result: SchemaCommit) -> SchemaChanged:
    [event] = result.events
    assert isinstance(event, SchemaChanged)

    return event


def schema_of(scene: Scene) -> Schema:
    table = scene.table()
    assert table is not None

    return table.schema


class TestRefreshEvolvesTheTable:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()

    def test_adds_the_merged_columns_and_announces_a_refresh(self) -> None:
        result = refresh(self.scene)

        event = schema_changed_in(result)
        assert result.decision is CommitDecision.EVOLVED
        assert result.table == self.scene.table()
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY
        assert event.cause is SchemaChangeCause.REFRESH
        assert event.changes == (QUANTITY_ADDED,)
        assert event.previous_fingerprint == INVENTORY_SCHEMA.fingerprint()
        assert event.fingerprint == QUANTITY_FINGERPRINT

    def test_identifies_the_change_differently_from_the_same_change_made_by_ingest(
        self,
    ) -> None:
        result = refresh(self.scene)

        ingest_scene = Scene(table_contract(evolution=ADDITIVE))
        ingest_before = ingest_scene.create_table()
        ingest_result = ingest_scene.commit(INVENTORY_WITH_QUANTITY)
        ingest_id = ingest_scene.change_id(INVENTORY_WITH_QUANTITY, ingest_before)
        assert change_ids_of(ingest_result) == [ingest_id]
        assert len(change_ids_of(result)) == 1
        assert change_ids_of(result) != [ingest_id]

    def test_keeps_the_change_applying_until_its_delivery_is_confirmed(self) -> None:
        result = refresh(self.scene)

        [record] = self.scene.changes()
        assert record.id == change_ids_of(result)[0]
        assert record.status is ChangeStatus.APPLYING
        assert record.observed_fingerprint == QUANTITY_FINGERPRINT
        assert record.target_fingerprint == QUANTITY_FINGERPRINT
        assert record.base_version_id == self.before.version_id

        self.scene.confirm(result)

        assert [change.status for change in self.scene.changes()] == [
            ChangeStatus.APPLIED
        ]

    def test_announces_the_same_event_when_asked_twice_before_confirmation(
        self,
    ) -> None:
        first = refresh(self.scene)

        second = refresh(self.scene)

        assert change_ids_of(second) == change_ids_of(first)
        assert schema_of(self.scene) == INVENTORY_WITH_QUANTITY
        assert len(self.scene.changes()) == 1

    def test_reports_a_quarantine_when_the_merged_schema_conflicts_with_the_table(
        self,
    ) -> None:
        result = refresh(self.scene, ID_AS_TEXT)

        [event] = result.events
        assert result.decision is CommitDecision.QUARANTINED
        assert isinstance(event, SchemaQuarantined)
        assert self.scene.table() == self.before


class TestRefreshResumesInterruptedChanges:
    @pytest.mark.parametrize("writes_before_crashing", [False, True])
    def test_finishes_the_interrupted_refresh_under_its_own_id_and_cause(
        self, writes_before_crashing: bool
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        scene.use_catalog(CrashingCatalog(scene.lake.catalog, writes_before_crashing))
        with pytest.raises(SimulatedCrash):
            refresh(scene)
        [interrupted] = scene.changes()
        scene.use_catalog(scene.lake.catalog)

        result = refresh(scene)

        event = schema_changed_in(result)
        assert result.decision is CommitDecision.EVOLVED
        assert change_ids_of(result) == [interrupted.id]
        assert event.cause is SchemaChangeCause.REFRESH
        assert event.changes == (QUANTITY_ADDED,)
        assert event.previous_fingerprint == INVENTORY_SCHEMA.fingerprint()
        assert event.fingerprint == QUANTITY_FINGERPRINT
        assert schema_of(scene) == INVENTORY_WITH_QUANTITY
        assert [change.id for change in scene.changes()] == [interrupted.id]

        scene.confirm(result)

        assert [change.status for change in scene.changes()] == [ChangeStatus.APPLIED]

    def test_resumes_in_a_new_invocation_with_the_same_event_id(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        scene.create_table()
        first = refresh(scene)
        scene.start_new_invocation()

        resumed = refresh(scene)

        assert change_ids_of(resumed) == change_ids_of(first)
        assert schema_changed_in(resumed).event_id == schema_changed_in(first).event_id
        assert schema_changed_in(resumed).cause is SchemaChangeCause.REFRESH


class TestRefreshIsNotAnsweredFromTheIngestMemo:
    def test_evolves_after_an_ingest_commit_only_proposed_the_same_evidence(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        before = scene.create_table()
        proposed = scene.commit(INVENTORY_WITH_QUANTITY)
        proposal_id = scene.change_id(INVENTORY_WITH_QUANTITY, before)
        approving = table_contract(evolution=ADDITIVE)

        result = scene.committer.refresh(
            approving, INVENTORY_WITH_QUANTITY, scene.sample
        )

        statuses = {change.id: change.status for change in scene.changes()}
        assert proposed.decision is CommitDecision.PROPOSED
        assert result.decision is CommitDecision.EVOLVED
        assert schema_of(scene) == INVENTORY_WITH_QUANTITY
        assert statuses[proposal_id] is ChangeStatus.PROPOSED
        assert statuses[change_ids_of(result)[0]] is ChangeStatus.APPLYING
        assert len(statuses) == 2

    def test_evolves_through_ingest_after_a_refresh_only_proposed_the_same_evidence(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        scene.create_table()
        proposed = refresh(scene)
        approving = table_contract(evolution=ADDITIVE)

        result = scene.committer.commit(
            approving, INVENTORY_WITH_QUANTITY, scene.sample
        )

        assert proposed.decision is CommitDecision.PROPOSED
        assert result.decision is CommitDecision.EVOLVED
        assert schema_of(scene) == INVENTORY_WITH_QUANTITY


class TestRefreshNeverCreatesTheTable:
    def test_reports_the_table_missing_even_when_the_contract_bootstraps(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

        result = refresh(scene, INVENTORY_SCHEMA)

        announcement = SchemaQuarantined.table_missing(scene.ref, scene.sample, NOW)
        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (announcement,)
        )
        assert scene.table() is None
        assert scene.changes() == []
        assert scene.state.writes == []


class TestRefreshLeavesOtherOwnersAlone:
    @pytest.mark.parametrize("owner", [FOREIGN_DEPLOYMENT, None])
    def test_reports_not_owned_for_a_table_it_does_not_own(
        self, owner: str | None
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        foreign = scene.create_table(owner=owner)

        result = refresh(scene)

        assert result == SchemaCommit(CommitDecision.NOT_OWNED, foreign)
        assert scene.table() == foreign
        assert scene.changes() == []


class TestRefreshWithNothingToChange:
    def test_reports_unchanged_when_the_merged_schema_is_the_table_schema(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()

        result = refresh(scene, INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.table() == before
        assert scene.changes() == []


class TestApproveProposals:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=MANUAL))
        self.scene.create_table(INVENTORY_WITH_QUANTITY)

    def keep(
        self,
        change_id: str,
        status: ChangeStatus = ChangeStatus.PROPOSED,
        observed: Schema = INVENTORY_WITH_QUANTITY,
    ) -> ChangeRecord:
        record = self.scene.record(change_id, status, (QUANTITY_ADDED,), observed)
        self.scene.lake.state.record_change(record)

        return record

    def test_approves_a_proposal_of_the_observed_evidence_and_keeps_its_details(
        self,
    ) -> None:
        proposal = self.keep("proposal-1")

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ("proposal-1",)
        assert self.scene.changes() == [proposal.with_status(ChangeStatus.APPROVED)]
        assert self.scene.state.writes == ["record_change"]

    def test_leaves_a_proposal_of_other_evidence_proposed(self) -> None:
        proposal = self.keep("proposal-1", observed=INVENTORY_SCHEMA)

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ()
        assert self.scene.changes() == [proposal]
        assert self.scene.state.writes == []

    @pytest.mark.parametrize("status", NON_PROPOSED_STATUSES)
    def test_leaves_changes_that_are_not_proposals_alone(
        self, status: ChangeStatus
    ) -> None:
        change = self.keep("change-1", status)

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ()
        assert self.scene.changes() == [change]
        assert self.scene.state.writes == []

    def test_returns_the_approved_ids_sorted(self) -> None:
        for minutes, change_id in enumerate(["proposal-c", "proposal-a", "proposal-b"]):
            proposal = self.scene.record(
                change_id,
                ChangeStatus.PROPOSED,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
            )
            self.scene.lake.state.record_change(
                replace(proposal, created_at=NOW + timedelta(minutes=minutes))
            )

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ("proposal-a", "proposal-b", "proposal-c")

    def test_approves_the_proposals_of_every_given_fingerprint(self) -> None:
        self.keep("proposal-quantity")
        self.keep("proposal-plain", observed=INVENTORY_SCHEMA)

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, {QUANTITY_FINGERPRINT, OTHER_FINGERPRINT}
        )

        assert approved == ("proposal-plain", "proposal-quantity")

    def test_does_nothing_for_an_empty_set_of_fingerprints(self) -> None:
        proposal = self.keep("proposal-1")

        approved = self.scene.committer.approve_proposals(self.scene.contract, [])

        assert approved == ()
        assert self.scene.changes() == [proposal]
        assert self.scene.state.writes == []

    def test_leaves_the_proposals_of_other_tables_alone(self) -> None:
        proposal = replace(
            self.scene.record(
                "proposal-1",
                ChangeStatus.PROPOSED,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
            ),
            table=OTHER_TABLE,
        )
        self.scene.lake.state.record_change(proposal)

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ()
        assert list(self.scene.lake.state.changes(OTHER_TABLE)) == [proposal]
        assert self.scene.state.writes == []

    def test_approves_each_proposal_only_once(self) -> None:
        self.keep("proposal-1")
        self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        again = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert again == ()
        assert [change.status for change in self.scene.changes()] == [
            ChangeStatus.APPROVED
        ]


class TestApproveProposalsOfChangesTheTableLacks:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=MANUAL))
        self.scene.create_table()
        self.proposal = self.scene.record(
            "proposal-1",
            ChangeStatus.PROPOSED,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
        )
        self.scene.lake.state.record_change(self.proposal)

    def test_leaves_the_proposal_proposed(self) -> None:
        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ()
        assert self.scene.changes() == [self.proposal]
        assert self.scene.state.writes == []

    def test_approves_it_once_the_table_holds_the_change(self) -> None:
        stale_table = self.scene.table()
        assert stale_table is not None
        self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )
        self.scene.lake.catalog.update_schema(stale_table, INVENTORY_WITH_QUANTITY)

        approved = self.scene.committer.approve_proposals(
            self.scene.contract, [QUANTITY_FINGERPRINT]
        )

        assert approved == ("proposal-1",)
        assert self.scene.changes() == [
            self.proposal.with_status(ChangeStatus.APPROVED)
        ]
