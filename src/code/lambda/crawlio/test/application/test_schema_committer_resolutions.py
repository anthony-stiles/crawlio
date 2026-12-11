from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.events import SchemaChangeProposed, SchemaQuarantined
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeStatus

from .application_fixtures import ADDITIVE, INVENTORY_SCHEMA, table_contract
from .schema_committer_fixtures import QUANTITY_ADDED, Scene

AUTO = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
ID_WIDENED = SchemaChange(
    ChangeKind.TYPE_WIDENED, "id", PrimitiveType("int"), PrimitiveType("bigint")
)
ID_NARROWER_IN_FILE = SchemaChange(
    ChangeKind.TYPE_NARROWER_IN_FILE,
    "id",
    PrimitiveType("bigint"),
    PrimitiveType("int"),
)
INT_ID_SCHEMA = Schema((Column.of("id", "int"), Column.of("name", "string")))
INT_ID_WITH_QUANTITY = INT_ID_SCHEMA.with_columns((Column.of("quantity", "int"),))
BIGINT_ID_WITH_QUANTITY = INVENTORY_SCHEMA.with_columns((Column.of("quantity", "int"),))


class TestEvolutionWithAProposalTheReadersCannotTake:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=AUTO))
        self.before = self.scene.create_table(INT_ID_SCHEMA)
        self.result = self.scene.commit(BIGINT_ID_WITH_QUANTITY)
        self.evolution_id = self.scene.change_id(BIGINT_ID_WITH_QUANTITY, self.before)
        self.proposal_id = self.scene.change_id(
            BIGINT_ID_WITH_QUANTITY, self.scene.table()
        )

    def proposal_event(self) -> SchemaChangeProposed:
        proposal = self.result.events[1]
        assert isinstance(proposal, SchemaChangeProposed)

        return proposal

    def test_applies_the_additive_change_and_proposes_the_unsafe_widening(
        self,
    ) -> None:
        assert self.result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    self.evolution_id,
                    (QUANTITY_ADDED,),
                    INT_ID_SCHEMA,
                    INT_ID_WITH_QUANTITY,
                ),
                self.scene.proposal(self.proposal_id, (ID_WIDENED,)),
            ),
        )

    def test_proposes_the_widening_with_the_reason_it_is_not_applied(self) -> None:
        [widening] = self.proposal_event().changes

        assert widening.change == ID_WIDENED
        assert widening.requested is EvolutionAction.APPLY
        assert widening.effective is EvolutionAction.PROPOSE
        assert widening.reason is not None

    def test_records_the_applied_change_with_its_resolution(self) -> None:
        record = self.scene.lake.state.find_change(self.scene.ref, self.evolution_id)

        assert record is not None
        assert record.status is ChangeStatus.APPLYING
        assert record.changes == (
            ResolvedChange(
                QUANTITY_ADDED, EvolutionAction.APPLY, EvolutionAction.APPLY
            ),
        )

    def test_records_the_proposal_with_the_resolutions_of_its_event(self) -> None:
        record = self.scene.lake.state.find_change(self.scene.ref, self.proposal_id)

        assert record is not None
        assert record.status is ChangeStatus.PROPOSED
        assert record.changes == self.proposal_event().changes


class TestQuarantineOfAFileNarrowerThanTheTable:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table(INVENTORY_SCHEMA)
        self.result = self.scene.commit(INT_ID_SCHEMA)
        self.quarantine_id = self.scene.change_id(INT_ID_SCHEMA, self.before)

    def quarantine_event(self) -> SchemaQuarantined:
        quarantine = self.result.events[0]
        assert isinstance(quarantine, SchemaQuarantined)

        return quarantine

    def test_quarantines_the_object_and_leaves_the_table_alone(self) -> None:
        assert self.result == SchemaCommit(
            CommitDecision.QUARANTINED,
            self.before,
            (self.scene.quarantine(self.quarantine_id, (ID_NARROWER_IN_FILE,)),),
        )
        assert self.scene.table() == self.before

    def test_quarantines_the_change_with_the_reason_it_is_not_ignored(self) -> None:
        [narrower] = self.quarantine_event().changes

        assert narrower.change == ID_NARROWER_IN_FILE
        assert narrower.requested is EvolutionAction.IGNORE
        assert narrower.effective is EvolutionAction.QUARANTINE
        assert narrower.reason is not None

    def test_records_the_quarantine_with_the_resolutions_of_its_event(self) -> None:
        record = self.scene.lake.state.find_change(self.scene.ref, self.quarantine_id)

        assert record is not None
        assert record.status is ChangeStatus.QUARANTINED
        assert record.changes == self.quarantine_event().changes
