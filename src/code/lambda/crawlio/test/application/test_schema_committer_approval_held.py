import pytest
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionPolicy,
    EvolutionPreset,
    SchemaChange,
)
from crawlio.domain.hive_types import ArrayType, HiveType, PrimitiveType
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import table_contract
from .schema_committer_fixtures import QUANTITY_ADDED, Scene
from .typed_evidence_fixtures import BIGINT, INT, schema_of, struct_of

TINYINT = PrimitiveType("tinyint")
SMALLINT = PrimitiveType("smallint")

TINYINT_TO_INT = SchemaChange(ChangeKind.TYPE_WIDENED, "p.q", TINYINT, INT)
TINYINT_TO_SMALLINT = SchemaChange(ChangeKind.TYPE_WIDENED, "p.q", TINYINT, SMALLINT)
SOLE_FIELD_ADDED = SchemaChange(ChangeKind.FIELD_ADDED, "p.x", None, INT)
ELEMENT_FIELD_WIDENED = SchemaChange(
    ChangeKind.TYPE_WIDENED, "items.element.qty", SMALLINT, INT
)

ATHENA_ONLY = ReaderSet((Reader.ATHENA_V3,))
SPARK_ONLY = ReaderSet((Reader.SPARK_3_5,))
READERS_THAT_REJECT_INT_TO_BIGINT = [ReaderSet.unknown(), SPARK_ONLY]


def p_with_q(hive_type: HiveType) -> Schema:
    return schema_of(p=struct_of(q=hive_type))


def manual_scene(readers: ReaderSet | None = None) -> Scene:
    policy = (
        EvolutionPolicy.from_preset(EvolutionPreset.MANUAL)
        if readers is None
        else EvolutionPolicy.from_preset(EvolutionPreset.MANUAL, readers=readers)
    )

    return Scene(table_contract(evolution=policy))


def propose(
    scene: Scene,
    observed: Schema,
    *changes: SchemaChange,
    change_id: str = "proposal-1",
) -> ChangeRecord:
    proposal = scene.record(change_id, ChangeStatus.PROPOSED, changes, observed)
    scene.lake.state.record_change(proposal)

    return proposal


def approve(scene: Scene, observed: Schema) -> tuple[str, ...]:
    return scene.committer.approve_proposals(scene.contract, [observed.fingerprint()])


def move_table_to(scene: Scene, schema: Schema) -> None:
    table = scene.table()
    assert table is not None
    scene.lake.catalog.update_schema(table, schema)


class TestAWideningThatWasRolledBack:
    def setup_method(self) -> None:
        self.scene = manual_scene()
        self.observed = p_with_q(INT)
        self.scene.create_table(p_with_q(TINYINT))
        self.proposal = propose(self.scene, self.observed, TINYINT_TO_INT)

    def test_does_not_approve_it_after_refreshes_widened_and_rolled_back_the_column(
        self,
    ) -> None:
        for schema in (p_with_q(SMALLINT), p_with_q(INT), p_with_q(SMALLINT)):
            move_table_to(self.scene, schema)

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]
        assert self.scene.state.writes == []

    def test_does_not_approve_it_while_the_table_holds_only_a_narrower_type(
        self,
    ) -> None:
        move_table_to(self.scene, p_with_q(SMALLINT))

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]

    def test_does_not_approve_it_while_the_table_still_holds_the_previous_type(
        self,
    ) -> None:
        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]

    def test_approves_it_once_the_table_holds_the_requested_type(self) -> None:
        move_table_to(self.scene, p_with_q(INT))

        approved = approve(self.scene, self.observed)

        assert approved == ("proposal-1",)
        assert self.scene.changes() == [
            self.proposal.with_status(ChangeStatus.APPROVED)
        ]

    def test_approves_it_when_the_table_is_back_at_the_requested_type_after_a_rollback(
        self,
    ) -> None:
        for schema in (p_with_q(SMALLINT), p_with_q(INT)):
            move_table_to(self.scene, schema)

        approved = approve(self.scene, self.observed)

        assert approved == ("proposal-1",)


class TestAWideningTheTableHoldsAtAWiderType:
    def test_approves_it_for_readers_that_accept_the_wider_type(self) -> None:
        scene = manual_scene(ATHENA_ONLY)
        observed = p_with_q(INT)
        scene.create_table(p_with_q(BIGINT))
        proposal = propose(scene, observed, TINYINT_TO_INT)

        approved = approve(scene, observed)

        assert approved == ("proposal-1",)
        assert scene.changes() == [proposal.with_status(ChangeStatus.APPROVED)]

    @pytest.mark.parametrize("readers", READERS_THAT_REJECT_INT_TO_BIGINT)
    def test_leaves_it_proposed_for_readers_that_reject_the_wider_type(
        self, readers: ReaderSet
    ) -> None:
        scene = manual_scene(readers)
        observed = p_with_q(INT)
        scene.create_table(p_with_q(BIGINT))
        proposal = propose(scene, observed, TINYINT_TO_INT)

        approved = approve(scene, observed)

        assert approved == ()
        assert scene.changes() == [proposal]
        assert scene.state.writes == []

    def test_approves_a_small_integer_widening_the_table_widened_further_for_every_reader(
        self,
    ) -> None:
        scene = manual_scene()
        observed = p_with_q(SMALLINT)
        scene.create_table(p_with_q(INT))
        proposal = propose(scene, observed, TINYINT_TO_SMALLINT)

        approved = approve(scene, observed)

        assert approved == ("proposal-1",)
        assert scene.changes() == [proposal.with_status(ChangeStatus.APPROVED)]

    def test_leaves_it_proposed_when_the_table_holds_an_unrelated_type(self) -> None:
        scene = manual_scene(ATHENA_ONLY)
        observed = p_with_q(INT)
        scene.create_table(p_with_q(PrimitiveType("string")))
        proposal = propose(scene, observed, TINYINT_TO_INT)

        approved = approve(scene, observed)

        assert approved == ()
        assert scene.changes() == [proposal]


class TestAProposalThatAddsTheOnlyFieldOfAStruct:
    def setup_method(self) -> None:
        self.scene = manual_scene()
        self.observed = schema_of(p=struct_of(x=INT))
        self.proposal = propose(self.scene, self.observed, SOLE_FIELD_ADDED)

    def test_approves_it_once_the_table_holds_the_field(self) -> None:
        self.scene.create_table(schema_of(p=struct_of(x=INT)))

        approved = approve(self.scene, self.observed)

        assert approved == ("proposal-1",)
        assert self.scene.changes() == [
            self.proposal.with_status(ChangeStatus.APPROVED)
        ]

    def test_leaves_it_proposed_while_the_table_lacks_the_field(self) -> None:
        self.scene.create_table(schema_of(p=struct_of(y=INT)))

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]

    def test_leaves_it_proposed_while_the_table_lacks_the_struct(self) -> None:
        self.scene.create_table(schema_of(other=INT))

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]

    def test_approves_it_when_the_table_holds_the_field_next_to_others(self) -> None:
        self.scene.create_table(schema_of(p=struct_of(q=INT, x=INT)))

        approved = approve(self.scene, self.observed)

        assert approved == ("proposal-1",)


class TestAProposalWithSeveralChanges:
    def setup_method(self) -> None:
        self.scene = manual_scene()
        self.observed = schema_of(quantity=INT, p=struct_of(q=INT))

    def test_approves_it_when_the_table_holds_every_change(self) -> None:
        self.scene.create_table(schema_of(quantity=INT, p=struct_of(q=INT)))
        propose(self.scene, self.observed, QUANTITY_ADDED, TINYINT_TO_INT)

        approved = approve(self.scene, self.observed)

        assert approved == ("proposal-1",)

    def test_leaves_it_proposed_when_the_table_holds_only_some_changes(self) -> None:
        self.scene.create_table(schema_of(quantity=INT, p=struct_of(q=SMALLINT)))
        proposal = propose(self.scene, self.observed, QUANTITY_ADDED, TINYINT_TO_INT)

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [proposal]


class TestAProposalThatReachesIntoAnArray:
    def setup_method(self) -> None:
        self.scene = manual_scene()
        self.observed = schema_of(items=ArrayType(struct_of(qty=INT)))
        self.proposal = propose(self.scene, self.observed, ELEMENT_FIELD_WIDENED)

    def test_approves_it_when_the_element_holds_the_requested_type(self) -> None:
        self.scene.create_table(schema_of(items=ArrayType(struct_of(qty=INT))))

        approved = approve(self.scene, self.observed)

        assert approved == ("proposal-1",)

    def test_leaves_it_proposed_when_the_element_holds_the_narrower_type(self) -> None:
        self.scene.create_table(schema_of(items=ArrayType(struct_of(qty=SMALLINT))))

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]

    def test_leaves_it_proposed_when_the_element_holds_a_reader_unsafe_wider_type(
        self,
    ) -> None:
        self.scene.create_table(schema_of(items=ArrayType(struct_of(qty=BIGINT))))

        approved = approve(self.scene, self.observed)

        assert approved == ()
        assert self.scene.changes() == [self.proposal]
