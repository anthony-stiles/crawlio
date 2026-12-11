import pyarrow as pa
import pytest
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.rollback import rollback_change_id
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import RefreshFileOutcome
from crawlio.domain.events import EventType
from crawlio.domain.evolution import EvolutionPolicy, EvolutionPreset
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    parquet_bytes,
    table_contract,
)
from .ingest_fixtures import INVENTORY_ARROW, QUANTITY_FILE, do_nothing
from .refresh_fixtures import (
    INVENTORY_FILE,
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    INVENTORY_WITH_WEIGHT,
    PRICE_FILE,
    RefreshScene,
    outcomes_of,
)
from .rollback_fixtures import build_service

SPARK_READERS = ReaderSet((Reader.SPARK_3_5,))
ADDITIVE_FOR_SPARK = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=SPARK_READERS
)
BIGINT_QUANTITY_ARROW = INVENTORY_ARROW.append(pa.field("quantity", pa.int64()))
BIGINT_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]}, BIGINT_QUANTITY_ARROW
)
BIGINT_QUANTITY_AND_PRICE_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6], "price": [1.5, 2.5]},
    BIGINT_QUANTITY_ARROW.append(pa.field("price", pa.float64())),
)
WEIGHT_THEN_QUANTITY = INVENTORY_WITH_WEIGHT.with_columns(
    (Column.of("quantity", "int"),)
)
QUANTITY_FINGERPRINT = INVENTORY_WITH_QUANTITY.fingerprint()
INTERLOPERS = ["refresh", "ingest"]
SAME_OR_NEW_INVOCATION = pytest.mark.parametrize(
    "new_invocation", [False, True], ids=["same", "new"]
)


class TestRefreshLeavesAReaderUnsafeProposalProposed:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_SPARK))
        self.planned = self.scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        self.narrower = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.planned)
        self.scene.committer.before_refresh = self.ingest_the_narrower_column

    def ingest_the_narrower_column(self) -> None:
        self.scene.ingest(self.narrower)

    def test_plans_the_file_as_approvable_while_neither_column_exists(self) -> None:
        plan = self.scene.plan(self.source)

        assert [file.approves for file in plan.files] == [True]

    def test_keeps_the_proposal_proposed_when_ingest_added_the_narrower_column_first(
        self,
    ) -> None:
        self.scene.apply(self.source)

        statuses = [change.status for change in self.scene.changes()]
        assert ChangeStatus.APPROVED not in statuses
        assert statuses.count(ChangeStatus.PROPOSED) == 1

    def test_reports_nothing_approved(self) -> None:
        result = self.scene.apply(self.source)

        assert result.approved == ()

    def test_still_adds_the_reader_safe_column_and_keeps_the_narrower_type(
        self,
    ) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_keeps_the_proposal_proposed_when_the_widening_is_all_the_evidence_holds(
        self,
    ) -> None:
        widening = self.scene.put("bigint-quantity.parquet", BIGINT_QUANTITY_FILE)

        result = self.scene.apply(self.scene.from_files(widening))

        assert result.approved == ()
        assert ChangeStatus.APPROVED not in self.scene.change_statuses().values()
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY


class TestRefreshStillApprovesWhatItCommitted:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))
        self.version = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.proposal = self.scene.seed_change(
            "proposal-1", ChangeStatus.PROPOSED, QUANTITY_FINGERPRINT, self.version
        )

    def add_an_unrelated_column(self) -> None:
        self.scene.lake.catalog.update_schema(self.scene.table(), INVENTORY_WITH_WEIGHT)

    def test_approves_the_proposal_when_nothing_intervenes(self) -> None:
        result = self.scene.apply(self.scene.from_files(self.version))

        assert result.approved == (self.proposal.id,)
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_approves_the_proposal_when_an_unrelated_column_landed_first(self) -> None:
        self.scene.committer.before_refresh = self.add_an_unrelated_column

        result = self.scene.apply(self.scene.from_files(self.version))

        assert result.approved == (self.proposal.id,)
        assert self.scene.change_statuses()[self.proposal.id] is ChangeStatus.APPROVED
        assert self.scene.table().schema == WEIGHT_THEN_QUANTITY


class TestRefreshNeverReAddsAColumnThatWasRolledBack:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.plain = self.scene.put("plain.parquet", INVENTORY_FILE)
        self.scene.ingest(self.quantity)
        [self.added] = self.scene.changes()
        self.scene.committer.before_refresh = self.roll_back_the_quantity_column

    def roll_back_the_quantity_column(self) -> None:
        service = build_service(self.scene.lake, [self.scene.contract])
        service.apply(self.scene.ref, self.added.id, "operator-session-7")

    def changes_made_by_the_refresh(self) -> list[str]:
        known = {self.added.id, rollback_change_id(self.added)}

        return [change.id for change in self.scene.changes() if change.id not in known]

    def test_starts_with_the_column_ingested_and_the_plain_file_adding_nothing(
        self,
    ) -> None:
        plan = self.scene.plan(self.scene.from_files(self.plain))

        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY
        assert outcomes_of(plan) == [RefreshFileOutcome.UNCHANGED]

    def test_reports_the_table_unchanged(self) -> None:
        result = self.scene.apply(self.scene.from_files(self.plain))

        assert result.decision is CommitDecision.UNCHANGED

    def test_leaves_the_column_absent(self) -> None:
        self.scene.apply(self.scene.from_files(self.plain))

        assert self.scene.table().schema == INVENTORY_SCHEMA

    def test_delivers_no_schema_change_and_records_no_change(self) -> None:
        self.scene.apply(self.scene.from_files(self.plain))

        assert self.scene.sink.attempts == []
        assert self.changes_made_by_the_refresh() == []

    def test_adds_only_the_column_the_evidence_holds(self) -> None:
        priced = self.scene.put("price.parquet", PRICE_FILE)

        result = self.scene.apply(self.scene.from_files(priced))

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == INVENTORY_WITH_PRICE


@pytest.mark.parametrize("interloper", INTERLOPERS)
class TestRefreshReplaysItselfAfterTheTableMoved:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.price = self.scene.put("price.parquet", PRICE_FILE)
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.price)

    def refresh_quantity(self) -> None:
        self.scene.apply(self.scene.from_files(self.quantity))

    def ingest_quantity(self) -> None:
        self.scene.ingest(self.quantity)

    def quantity_lands_then_delivery_breaks(self, interloper: str) -> None:
        self.scene.committer.before_refresh = do_nothing
        if interloper == "refresh":
            self.refresh_quantity()
        else:
            self.ingest_quantity()
        self.scene.sink.rejected_types.add(EventType.SCHEMA_CHANGED)

    def interrupt_the_refresh(self, interloper: str, new_invocation: bool) -> None:
        self.scene.committer.before_refresh = lambda: (
            self.quantity_lands_then_delivery_breaks(interloper)
        )
        with pytest.raises(DeliveryFailed):
            self.scene.apply(self.source)
        self.scene.sink.recover()
        if new_invocation:
            self.scene.start_new_invocation()

    @SAME_OR_NEW_INVOCATION
    def test_resumes_its_own_change_instead_of_reporting_unchanged(
        self, interloper: str, new_invocation: bool
    ) -> None:
        self.interrupt_the_refresh(interloper, new_invocation)

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert result.readmits is True

    @SAME_OR_NEW_INVOCATION
    def test_resends_the_event_it_first_attempted(
        self, interloper: str, new_invocation: bool
    ) -> None:
        self.interrupt_the_refresh(interloper, new_invocation)
        *_, failed = self.scene.attempted_ids(EventType.SCHEMA_CHANGED)

        self.scene.apply(self.source)

        attempted = self.scene.attempted_ids(EventType.SCHEMA_CHANGED)
        assert attempted[-1] == failed
        assert attempted.count(failed) == 2

    @SAME_OR_NEW_INVOCATION
    def test_confirms_its_change_instead_of_stranding_it_applying(
        self, interloper: str, new_invocation: bool
    ) -> None:
        self.interrupt_the_refresh(interloper, new_invocation)

        self.scene.apply(self.source)

        assert ChangeStatus.APPLYING not in self.scene.change_statuses().values()
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_does_not_write_the_catalog_again_for_the_interrupted_refresh(
        self, interloper: str
    ) -> None:
        self.interrupt_the_refresh(interloper, new_invocation=True)
        writes_so_far = self.scene.catalog.update_attempts

        self.scene.apply(self.source)

        assert self.scene.catalog.update_attempts == writes_so_far


class TestRefreshReportsUnchangedOnceItsOwnChangeIsConfirmed:
    def test_leaves_the_confirmed_change_alone_when_run_again(self) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE))
        price = scene.put("price.parquet", PRICE_FILE)
        source = scene.from_files(price)
        scene.apply(source)

        again = scene.apply(source)

        assert again.decision is CommitDecision.UNCHANGED
        assert list(scene.change_statuses().values()) == [ChangeStatus.APPLIED]
        assert len(scene.attempted_ids(EventType.SCHEMA_CHANGED)) == 1
