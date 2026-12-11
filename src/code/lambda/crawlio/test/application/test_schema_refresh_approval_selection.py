import pytest
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import RefreshError, RefreshLatest
from crawlio.domain.events import EventType
from crawlio.domain.schema import Column
from crawlio.domain.state import ChangeStatus, ReceiptStatus

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    table_contract,
)
from .ingest_fixtures import QUANTITY_FILE
from .refresh_fixtures import (
    INVENTORY_WITH_PRICE,
    PRICE_FILE,
    TEXT_ID_FILE,
    WEIGHT_FILE,
    RefreshScene,
)
from .rollback_fixtures import build_service

PROPOSED_BEFORE_THE_REFRESH = "before-refresh"
PROPOSED_AFTER_THE_ROLLBACK = "after-rollback"
PROPOSAL_TIMINGS = [PROPOSED_BEFORE_THE_REFRESH, PROPOSED_AFTER_THE_ROLLBACK]
SAME_OR_NEW_INVOCATION = pytest.mark.parametrize(
    "new_invocation", [False, True], ids=["same", "new"]
)
INVENTORY_WITH_PRICE_AND_WEIGHT = INVENTORY_WITH_PRICE.with_columns(
    (Column.of("weight", "double"),)
)


class TestRefreshApprovesAProposalForAColumnItStillHolds:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.scene.ingest(self.quantity)
        [self.proposal] = self.scene.changes(ChangeStatus.PROPOSED)

    def test_starts_with_the_file_quarantined_and_the_column_absent(self) -> None:
        assert self.proposal.status is ChangeStatus.PROPOSED
        assert self.scene.table().schema == INVENTORY_SCHEMA

    def test_approves_the_proposal_for_the_column_the_refresh_added(self) -> None:
        result = self.scene.apply(self.scene.from_files(self.quantity))

        assert result.decision is CommitDecision.EVOLVED
        assert result.approved == (self.proposal.id,)
        assert self.scene.change_statuses()[self.proposal.id] is ChangeStatus.APPROVED
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY


@pytest.mark.parametrize("proposed", PROPOSAL_TIMINGS)
class TestRefreshDoesNotApproveAProposalForAColumnThatWasRolledBack:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.later_quantity = self.scene.put("later-quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.quantity)

    def roll_back_the_refresh(self) -> None:
        [refreshed] = self.scene.changes(ChangeStatus.APPLIED)
        service = build_service(self.scene.lake, [self.scene.contract])
        service.apply(self.scene.ref, refreshed.id, "operator-session-7")

    def arranged(self, proposed: str) -> None:
        if proposed == PROPOSED_BEFORE_THE_REFRESH:
            self.scene.ingest(self.quantity)
            self.scene.committer.before_approval = self.roll_back_the_refresh

            return
        self.scene.committer.before_approval = self.roll_back_then_propose

    def roll_back_then_propose(self) -> None:
        self.roll_back_the_refresh()
        self.scene.ingest(self.later_quantity)

    def test_reports_nothing_approved(self, proposed: str) -> None:
        self.arranged(proposed)

        result = self.scene.apply(self.source)

        assert result.approved == ()

    def test_leaves_the_proposal_proposed(self, proposed: str) -> None:
        self.arranged(proposed)

        self.scene.apply(self.source)

        assert ChangeStatus.APPROVED not in self.scene.change_statuses().values()
        assert len(self.scene.changes(ChangeStatus.PROPOSED)) == 1

    def test_leaves_the_column_absent(self, proposed: str) -> None:
        self.arranged(proposed)

        self.scene.apply(self.source)

        assert self.scene.table().schema == INVENTORY_SCHEMA


class TestRetryAfterAFailedDeliveryFinishesTheStrandedRefreshFirst:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.price = self.scene.put("price.parquet", PRICE_FILE)
        self.scene.seed_receipt(self.price, ReceiptStatus.QUARANTINED)
        self.scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)
        with pytest.raises(DeliveryFailed):
            self.scene.apply(RefreshLatest(1))
        self.stranded_ids = self.scene.attempted_ids(EventType.SCHEMA_CHANGED)
        self.scene.sink.recover()
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.scene.ingest(self.weight)

    def retry(self, new_invocation: bool) -> None:
        if new_invocation:
            self.scene.start_new_invocation()
        self.scene.apply(RefreshLatest(1))

    def test_starts_with_the_first_refresh_landed_but_undelivered(self) -> None:
        assert len(self.stranded_ids) == 1
        assert self.scene.delivered(EventType.SCHEMA_CHANGED) == []
        assert ChangeStatus.APPLYING in self.scene.change_statuses().values()
        assert self.scene.table().schema == INVENTORY_WITH_PRICE_AND_WEIGHT

    @SAME_OR_NEW_INVOCATION
    def test_delivers_the_original_event_once_under_its_original_id(
        self, new_invocation: bool
    ) -> None:
        self.retry(new_invocation)

        delivered = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert [envelope.id for envelope in delivered] == self.stranded_ids

    @SAME_OR_NEW_INVOCATION
    def test_leaves_no_change_applying(self, new_invocation: bool) -> None:
        self.retry(new_invocation)

        assert ChangeStatus.APPLYING not in self.scene.change_statuses().values()
        assert self.scene.changes(ChangeStatus.APPLIED) != []

    @SAME_OR_NEW_INVOCATION
    def test_keeps_the_table_as_the_first_refresh_and_ingest_left_it(
        self, new_invocation: bool
    ) -> None:
        self.retry(new_invocation)

        assert self.scene.table().schema == INVENTORY_WITH_PRICE_AND_WEIGHT

    def test_delivers_nothing_more_on_a_further_retry(self) -> None:
        self.retry(False)
        attempts_before = len(self.scene.sink.attempts)

        self.retry(True)

        assert len(self.scene.sink.attempts) == attempts_before


class TestRetryThatSelectsAFileTheFirstRefreshNeverSawStillDeliversTheStrandedEvent:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))
        self.price = self.scene.put("price.parquet", PRICE_FILE)
        self.scene.seed_receipt(self.price, ReceiptStatus.QUARANTINED)
        self.scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)
        with pytest.raises(DeliveryFailed):
            self.scene.apply(RefreshLatest(1))
        self.stranded_ids = self.scene.attempted_ids(EventType.SCHEMA_CHANGED)
        self.scene.sink.recover()
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.scene.ingest(self.weight)

    @SAME_OR_NEW_INVOCATION
    def test_delivers_the_stranded_event_before_the_event_of_the_new_selection(
        self, new_invocation: bool
    ) -> None:
        if new_invocation:
            self.scene.start_new_invocation()

        result = self.scene.apply(RefreshLatest(1))

        delivered = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert result.decision is CommitDecision.EVOLVED
        assert delivered[0].id == self.stranded_ids[0]
        assert len(delivered) == 2
        assert self.scene.table().schema == INVENTORY_WITH_PRICE_AND_WEIGHT

    @SAME_OR_NEW_INVOCATION
    def test_leaves_no_change_applying(self, new_invocation: bool) -> None:
        if new_invocation:
            self.scene.start_new_invocation()

        self.scene.apply(RefreshLatest(1))

        assert ChangeStatus.APPLYING not in self.scene.change_statuses().values()


class TestRetryThatFindsNothingToMergeStillDeliversTheStrandedEvent:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.price = self.scene.put("price.parquet", PRICE_FILE)
        self.scene.seed_receipt(self.price, ReceiptStatus.QUARANTINED)
        self.scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)
        with pytest.raises(DeliveryFailed):
            self.scene.apply(RefreshLatest(1))
        self.stranded_ids = self.scene.attempted_ids(EventType.SCHEMA_CHANGED)
        self.scene.sink.recover()
        self.conflicting = self.scene.put("text-id.parquet", TEXT_ID_FILE)
        self.scene.ingest(self.conflicting)

    def test_refuses_the_selection_but_delivers_the_stranded_event(self) -> None:
        with pytest.raises(RefreshError):
            self.scene.apply(RefreshLatest(1))

        delivered = self.scene.delivered(EventType.SCHEMA_CHANGED)
        assert [envelope.id for envelope in delivered] == self.stranded_ids
        assert ChangeStatus.APPLYING not in self.scene.change_statuses().values()
