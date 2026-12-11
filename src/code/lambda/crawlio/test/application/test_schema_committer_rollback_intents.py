from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.schema import Schema

from .application_fixtures import INVENTORY_WITH_QUANTITY
from .rollback_fixtures import (
    SAMPLE_OBJECT,
    RollbackScene,
    rollback_event_for,
)
from .schema_committer_fixtures import schema_changed_event_ids_of


class IngestSide:
    def __init__(self, scene: RollbackScene) -> None:
        self._scene = scene
        self._committer = SchemaCommitter(
            scene.lake.owned,
            TableCache(scene.lake.owned),
            scene.state,
            scene.lake.archive,
            scene.clock,
        )

    def commit(self, observed: Schema) -> SchemaCommit:
        return self._committer.commit(self._scene.contract, observed, SAMPLE_OBJECT)

    def confirm(self, result: SchemaCommit) -> None:
        self._committer.confirm_delivered(
            self._scene.ref, schema_changed_event_ids_of(result)
        )


class TestIngestOfTheSchemaAPendingRollbackIsUndoing:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.scene.catalog.crash_before_restore = True
        self.scene.interrupted_apply(self.change.id)
        self.scene.catalog.restore_calls = 0
        self.before = self.scene.current()
        staged = self.scene.rollback_of(self.change)
        assert staged is not None
        self.staged = staged
        self.ingest = IngestSide(self.scene)

    def test_resumes_nothing_and_publishes_no_event(self) -> None:
        result = self.ingest.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()

    def test_leaves_the_rollback_record_as_it_was(self) -> None:
        self.ingest.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.rollback_of(self.change) == self.staged

    def test_does_not_finish_the_rollback_when_the_ingest_is_confirmed(self) -> None:
        result = self.ingest.commit(INVENTORY_WITH_QUANTITY)

        self.ingest.confirm(result)

        assert self.scene.rollback_of(self.change) == self.staged

    def test_a_later_apply_still_restores_and_publishes_the_operator_event(
        self,
    ) -> None:
        result = self.ingest.commit(INVENTORY_WITH_QUANTITY)
        self.ingest.confirm(result)

        self.scene.apply(self.change.id)

        expected = rollback_event_for(
            self.change, self.before, self.scene.current(), self.staged.created_at
        )
        assert self.scene.sink.published == (self.scene.envelope_of(expected),)
        assert self.scene.catalog.restore_calls == 1
        self.scene.assert_rolled_back_once(self.change)
