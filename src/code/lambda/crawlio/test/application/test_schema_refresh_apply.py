from collections.abc import Callable
from dataclasses import dataclass

import pytest
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshError,
    RefreshFileOutcome,
    RefreshFrom,
    RefreshLatest,
)
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin, EventType
from crawlio.domain.state import ChangeStatus, ReceiptStatus

from .application_fixtures import (
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    table_contract,
)
from .ingest_fixtures import NOT_PARQUET, QUANTITY_FILE
from .refresh_fixtures import (
    ID_ONLY_FILE,
    INT_ID_FILE,
    INT_ID_QUANTITY_FILE,
    INT_ID_SCHEMA,
    INT_ID_WITH_QUANTITY,
    INVENTORY_FILE,
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    JSON_PRICE_FILE,
    JSON_QUANTITY_FILE,
    MANUAL_FOR_ATHENA,
    PRICE_FILE,
    RECEIPT_SPACING,
    TEXT_ID_QUANTITY_FILE,
    OwnershipLostCatalog,
    RefreshCall,
    RefreshScene,
    VanishingCatalog,
    approving_contract_of,
    json_contract,
    outcomes_of,
)
from .schema_committer_fixtures import (
    ID_AS_TEXT,
    ConflictingCatalog,
    change_id_for,
    schema_changed_event_ids_of,
)

MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED
BLOCKED = RefreshFileOutcome.BLOCKED
UNREADABLE = RefreshFileOutcome.UNREADABLE
OPERATOR_CORRELATION_ID = "operator-session-7"
UNRELATED_FINGERPRINT = INVENTORY_WITH_PRICE.fingerprint()
QUANTITY_FINGERPRINT = INVENTORY_WITH_QUANTITY.fingerprint()


class TestApplyEvolvesTheTable:
    def setup_method(self) -> None:
        self.contract = table_contract(evolution=MANUAL, mode=TableMode.SHADOW)
        self.scene = RefreshScene(self.contract)
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.before = self.scene.table()
        self.source = self.scene.from_files(self.version)
        self.planned = self.scene.plan(self.source)

    def test_evolves_the_catalog_table_to_the_planned_target(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert result.plan == self.planned
        assert result.readmits is True
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_commits_the_target_with_the_approving_contract_and_the_first_merged_file(
        self,
    ) -> None:
        self.scene.apply(self.source)

        assert self.scene.committer.refresh_calls == [
            RefreshCall(
                approving_contract_of(self.contract),
                INVENTORY_WITH_QUANTITY,
                self.planned.files[0].version,
            )
        ]

    def test_delivers_the_schema_change_as_an_operator_event(self) -> None:
        self.scene.apply(self.source, OPERATOR_CORRELATION_ID)

        [envelope] = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == OPERATOR_CORRELATION_ID
        assert envelope.mode is TableMode.SHADOW
        assert envelope.detail["cause"] == "refresh"
        assert envelope.detail["previousFingerprint"] == INVENTORY_SCHEMA.fingerprint()
        assert envelope.detail["fingerprint"] == INVENTORY_WITH_QUANTITY.fingerprint()

    def test_delivers_exactly_the_events_the_commit_produced(self) -> None:
        self.scene.apply(self.source)

        [commit] = self.scene.committer.refresh_results
        assert [
            envelope.id for envelope in self.scene.delivered(EventType.SCHEMA_CHANGED)
        ] == schema_changed_event_ids_of(commit)

    def test_identifies_the_change_differently_from_the_same_change_made_by_ingest(
        self,
    ) -> None:
        self.scene.apply(self.source)

        ingest_id = change_id_for(
            self.scene.ref, INVENTORY_WITH_QUANTITY, self.before.version_id
        )
        assert self.scene.delivered_change_ids() != [ingest_id]
        assert len(self.scene.delivered_change_ids()) == 1

    def test_confirms_the_change_once_it_is_delivered(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.delivered_change_ids() == list(self.scene.change_statuses())
        assert set(self.scene.change_statuses().values()) == {ChangeStatus.APPLIED}


class TestApplyChoosesTheSampleFile:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))

    def test_samples_the_first_merged_file_even_after_unchanged_ones(self) -> None:
        unchanged = self.scene.put("plain.parquet", INVENTORY_FILE)
        first_merged = self.scene.put("quantity.parquet", QUANTITY_FILE)
        second_merged = self.scene.put("price.parquet", PRICE_FILE)

        result = self.scene.apply(
            self.scene.from_files(unchanged, first_merged, second_merged)
        )

        assert outcomes_of(result.plan) == [UNCHANGED, MERGED, MERGED]
        [call] = self.scene.committer.refresh_calls
        assert call.sample == result.plan.files[1].version
        assert call.merged == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_samples_the_first_unchanged_file_when_nothing_merged(self) -> None:
        first = self.scene.put("plain-1.parquet", INVENTORY_FILE)
        second = self.scene.put("plain-2.parquet", INVENTORY_FILE)

        result = self.scene.apply(self.scene.from_files(first, second))

        [call] = self.scene.committer.refresh_calls
        assert call.sample == result.plan.files[0].version


class TestApplyWhenTheTableAlreadyHasTheSchema:
    def test_still_commits_so_that_a_resumed_change_can_finish(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("plain.parquet", INVENTORY_FILE)
        before = scene.table()

        result = scene.apply(scene.from_files(version))

        assert result.decision is CommitDecision.UNCHANGED
        assert result.readmits is True
        assert result.approved == ()
        assert [call.merged for call in scene.committer.refresh_calls] == [
            INVENTORY_SCHEMA
        ]
        assert scene.table() == before
        assert scene.changes() == []
        assert scene.sink.attempts == []


class TestApplyWithFilesThatDoNotMerge:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))

    def test_applies_the_files_that_merge_when_others_are_unreadable(self) -> None:
        junk = self.scene.put("junk.parquet", NOT_PARQUET)
        merged = self.scene.put("quantity.parquet", QUANTITY_FILE)

        result = self.scene.apply(self.scene.from_files(junk, merged))

        assert outcomes_of(result.plan) == [UNREADABLE, MERGED]
        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_applies_the_files_that_merge_when_others_are_blocked(self) -> None:
        blocked = self.scene.put("conflict.parquet", TEXT_ID_QUANTITY_FILE)
        merged = self.scene.put("price.parquet", PRICE_FILE)

        result = self.scene.apply(self.scene.from_files(blocked, merged))

        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_PRICE

    def test_refuses_without_touching_anything_when_no_file_merges(self) -> None:
        blocked = self.scene.put("conflict.parquet", TEXT_ID_QUANTITY_FILE)
        before = self.scene.table()

        with pytest.raises(RefreshError):
            self.scene.apply(self.scene.from_files(blocked))

        assert self.scene.table() == before
        assert self.scene.committer.refresh_calls == []
        assert self.scene.changes() == []
        assert self.scene.sink.attempts == []

    def test_refuses_keys_missing_from_the_store_when_nothing_else_merges(self) -> None:
        missing = self.scene.key_of("gone.parquet")

        with pytest.raises(RefreshError):
            self.scene.apply(RefreshFrom((missing,)))

        assert self.scene.committer.refresh_calls == []


class TestApplyReplaysAfterAFailedDelivery:
    @pytest.mark.parametrize("new_invocation", [False, True], ids=["same", "new"])
    def test_resends_the_same_event_without_writing_the_catalog_again(
        self, new_invocation: bool
    ) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        source = scene.from_files(version)
        scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)
        with pytest.raises(DeliveryFailed):
            scene.apply(source)
        failed_ids = scene.attempted_ids(EventType.SCHEMA_CHANGED)
        scene.sink.recover()
        if new_invocation:
            scene.start_new_invocation()

        result = scene.apply(source)

        assert len(failed_ids) == 1
        assert outcomes_of(result.plan) == [UNCHANGED]
        assert result.readmits is True
        assert [
            envelope.id for envelope in scene.delivered(EventType.SCHEMA_CHANGED)
        ] == failed_ids
        assert scene.catalog.update_attempts == 1
        assert scene.table().schema == INVENTORY_WITH_QUANTITY
        assert list(scene.change_statuses().values()) == [ChangeStatus.APPLIED]
        assert list(scene.change_statuses()) == scene.delivered_change_ids()

    def test_keeps_the_change_applying_while_delivery_keeps_failing(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)

        with pytest.raises(DeliveryFailed) as failure:
            scene.apply(scene.from_files(version))

        assert failure.value.failed_ids == frozenset(
            scene.attempted_ids(EventType.SCHEMA_CHANGED)
        )
        assert scene.delivered(EventType.SCHEMA_CHANGED) == []
        assert list(scene.change_statuses().values()) == [ChangeStatus.APPLYING]
        assert scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_approves_nothing_while_delivery_keeps_failing(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        scene.seed_change(
            "pending-proposal", ChangeStatus.PROPOSED, QUANTITY_FINGERPRINT, version
        )
        scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)

        with pytest.raises(DeliveryFailed):
            scene.apply(scene.from_files(version))

        assert scene.committer.approvals == []
        assert scene.change_statuses()["pending-proposal"] is ChangeStatus.PROPOSED


class TestApplyApprovesTheProposalsItResolved:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)

    def test_approves_the_proposal_ingest_raised_for_the_same_evidence(self) -> None:
        self.scene.ingest(self.version)
        [proposal] = self.scene.changes(ChangeStatus.PROPOSED)

        result = self.scene.apply(self.scene.from_files(self.version))

        assert result.approved == (proposal.id,)
        assert self.scene.change_statuses()[proposal.id] is ChangeStatus.APPROVED
        assert self.scene.committer.approvals == [
            (self.scene.ref, frozenset({proposal.observed_fingerprint}))
        ]

    def test_returns_the_approved_ids_sorted_and_leaves_other_evidence_proposed(
        self,
    ) -> None:
        for change_id, fingerprint in [
            ("proposal-b", QUANTITY_FINGERPRINT),
            ("proposal-a", QUANTITY_FINGERPRINT),
            ("proposal-other", UNRELATED_FINGERPRINT),
        ]:
            self.scene.seed_change(
                change_id, ChangeStatus.PROPOSED, fingerprint, self.version
            )
            self.scene.lake.clock.advance(RECEIPT_SPACING)

        result = self.scene.apply(self.scene.from_files(self.version))

        assert result.approved == ("proposal-a", "proposal-b")
        statuses = self.scene.change_statuses()
        assert statuses["proposal-a"] is ChangeStatus.APPROVED
        assert statuses["proposal-b"] is ChangeStatus.APPROVED
        assert statuses["proposal-other"] is ChangeStatus.PROPOSED

    def test_leaves_proposals_of_other_statuses_alone(self) -> None:
        for change_id, status in [
            ("rejected-change", ChangeStatus.REJECTED),
            ("rolled-back-change", ChangeStatus.ROLLED_BACK),
            ("superseded-change", ChangeStatus.SUPERSEDED),
        ]:
            self.scene.seed_change(
                change_id, status, QUANTITY_FINGERPRINT, self.version
            )

        result = self.scene.apply(self.scene.from_files(self.version))

        assert result.approved == ()
        statuses = self.scene.change_statuses()
        assert statuses["rejected-change"] is ChangeStatus.REJECTED
        assert statuses["rolled-back-change"] is ChangeStatus.ROLLED_BACK
        assert statuses["superseded-change"] is ChangeStatus.SUPERSEDED

    def test_approves_proposals_when_the_table_already_had_the_evidence(self) -> None:
        self.scene.apply(self.scene.from_files(self.version))
        self.scene.seed_change(
            "late-proposal", ChangeStatus.PROPOSED, QUANTITY_FINGERPRINT, self.version
        )

        result = self.scene.apply(self.scene.from_files(self.version))

        assert result.decision is CommitDecision.UNCHANGED
        assert result.approved == ("late-proposal",)
        assert self.scene.change_statuses()["late-proposal"] is ChangeStatus.APPROVED

    def test_approves_only_the_evidence_of_files_that_are_safe_to_read(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL), schema=INT_ID_SCHEMA)
        unsafe = scene.put("wide.parquet", INVENTORY_FILE)
        safe = scene.put("narrow.parquet", INT_ID_QUANTITY_FILE)
        scene.seed_change(
            "unsafe-proposal",
            ChangeStatus.PROPOSED,
            INVENTORY_SCHEMA.fingerprint(),
            unsafe,
        )
        scene.seed_change(
            "safe-proposal",
            ChangeStatus.PROPOSED,
            INT_ID_WITH_QUANTITY.fingerprint(),
            safe,
        )

        result = scene.apply(scene.from_files(unsafe, safe))

        assert outcomes_of(result.plan) == [UNCHANGED, MERGED]
        assert result.approved == ("safe-proposal",)
        assert scene.committer.approvals == [
            (scene.ref, frozenset({INT_ID_WITH_QUANTITY.fingerprint()}))
        ]
        assert scene.change_statuses()["unsafe-proposal"] is ChangeStatus.PROPOSED
        assert scene.table().schema == INT_ID_WITH_QUANTITY

    def test_does_not_approve_when_the_only_file_is_reader_unsafe(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL), schema=INT_ID_SCHEMA)
        unsafe = scene.put("wide.parquet", INVENTORY_FILE)
        scene.seed_change(
            "unsafe-proposal",
            ChangeStatus.PROPOSED,
            INVENTORY_SCHEMA.fingerprint(),
            unsafe,
        )

        result = scene.apply(scene.from_files(unsafe))

        assert result.approved == ()
        assert scene.change_statuses()["unsafe-proposal"] is ChangeStatus.PROPOSED
        assert scene.table().schema == INT_ID_SCHEMA


@dataclass(frozen=True, slots=True)
class HeldBackCase:
    decision: CommitDecision
    sabotage: Callable[[RefreshScene], None]
    delivers_events: bool


def lose_the_table(scene: RefreshScene) -> None:
    vanishing = VanishingCatalog(scene.lake.catalog)
    scene.use_catalog(vanishing)
    scene.committer.before_refresh = vanishing.vanish


def lose_ownership(scene: RefreshScene) -> None:
    scene.use_catalog(OwnershipLostCatalog(scene.lake.catalog))


def turn_id_into_text(scene: RefreshScene) -> None:
    def turn() -> None:
        scene.lake.catalog.update_schema(scene.table(), ID_AS_TEXT)

    scene.committer.before_refresh = turn


def conflict_on_every_update(scene: RefreshScene) -> None:
    scene.use_catalog(ConflictingCatalog(scene.lake.catalog))


HELD_BACK_CASES = [
    pytest.param(
        HeldBackCase(CommitDecision.TABLE_MISSING, lose_the_table, True),
        id="table-missing",
    ),
    pytest.param(
        HeldBackCase(CommitDecision.NOT_OWNED, lose_ownership, False), id="not-owned"
    ),
    pytest.param(
        HeldBackCase(CommitDecision.QUARANTINED, turn_id_into_text, True),
        id="quarantined",
    ),
    pytest.param(
        HeldBackCase(CommitDecision.CONFLICTED, conflict_on_every_update, False),
        id="conflicted",
    ),
]


class TestApplyWhenTheCommitIsHeldBack:
    @pytest.mark.parametrize("case", HELD_BACK_CASES)
    def test_reports_the_decision_and_approves_and_readmits_nothing(
        self, case: HeldBackCase
    ) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        scene.seed_change(
            "pending-proposal", ChangeStatus.PROPOSED, QUANTITY_FINGERPRINT, version
        )
        case.sabotage(scene)

        result = scene.apply(scene.from_files(version))

        assert result.decision is case.decision
        assert result.approved == ()
        assert result.readmits is False
        assert scene.change_statuses()["pending-proposal"] is ChangeStatus.PROPOSED

    @pytest.mark.parametrize("case", HELD_BACK_CASES)
    def test_delivers_whatever_events_the_commit_produced_as_operator_events(
        self, case: HeldBackCase
    ) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        case.sabotage(scene)

        scene.apply(scene.from_files(version), OPERATOR_CORRELATION_ID)

        [commit] = scene.committer.refresh_results
        assert commit.decision is case.decision
        assert (len(commit.events) > 0) is case.delivers_events
        assert [envelope.id for envelope in scene.sink.accepted] == [
            event.event_id for event in commit.events
        ]
        assert {envelope.origin for envelope in scene.sink.accepted} <= {
            EventOrigin.OPERATOR
        }
        assert {envelope.correlation_id for envelope in scene.sink.accepted} <= {
            OPERATOR_CORRELATION_ID
        }


class TestApplyKeepsOpenxPathsInStep:
    @pytest.mark.parametrize(
        ("files", "expected_paths"),
        [
            pytest.param([JSON_QUANTITY_FILE], "id,name,quantity", id="one-column"),
            pytest.param(
                [JSON_PRICE_FILE, JSON_QUANTITY_FILE],
                "id,name,price,quantity",
                id="two-columns-in-file-order",
            ),
        ],
    )
    def test_lists_the_columns_a_refresh_adds_in_the_json_paths(
        self, files: list[bytes], expected_paths: str
    ) -> None:
        scene = RefreshScene(json_contract(MANUAL))
        versions = [
            scene.put(f"part-{position}.json", data)
            for position, data in enumerate(files)
        ]

        scene.apply(scene.from_files(*versions))

        serde_parameters = scene.table().storage_format.serde_parameters
        assert serde_parameters["paths"] == expected_paths


class TestApplyFromLatestReceipts:
    def test_evolves_the_table_from_the_newest_quarantined_files(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        committed = scene.put("plain.parquet", INVENTORY_FILE)
        quarantined = scene.put("quantity.parquet", QUANTITY_FILE)
        scene.seed_receipt(committed, ReceiptStatus.COMMITTED)
        scene.seed_receipt(quarantined, ReceiptStatus.QUARANTINED)

        result = scene.apply(RefreshLatest(2))

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [UNCHANGED, MERGED]
        assert scene.table().schema == INVENTORY_WITH_QUANTITY


class TestApplyResultLines:
    def test_reports_the_decision_and_the_approved_changes(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        scene.seed_change(
            "proposal-a", ChangeStatus.PROPOSED, QUANTITY_FINGERPRINT, version
        )

        result = scene.apply(scene.from_files(version))

        text = "\n".join(result.lines())
        assert CommitDecision.EVOLVED.value in text
        assert "proposal-a" in text
        assert version.key.uri in text


class TestApplyLeavesOtherTypesAlone:
    def test_keeps_a_wider_table_column_when_a_file_carries_a_narrower_type(
        self,
    ) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL_FOR_ATHENA))
        version = scene.put("narrow.parquet", INT_ID_FILE)
        before = scene.table()

        result = scene.apply(scene.from_files(version))

        assert result.decision is CommitDecision.UNCHANGED
        assert scene.table() == before

    def test_keeps_columns_a_file_does_not_carry(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("id-only.parquet", ID_ONLY_FILE)
        before = scene.table()

        result = scene.apply(scene.from_files(version))

        assert result.decision is CommitDecision.UNCHANGED
        assert scene.table() == before
