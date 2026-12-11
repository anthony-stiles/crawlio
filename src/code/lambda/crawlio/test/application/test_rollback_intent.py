import hashlib

import pytest
from crawlio.application.rollback import rollback_change_id
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin
from crawlio.domain.state import ArchivedSnapshot, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .rollback_fixtures import (
    CONTRACT,
    FIVE_MINUTES,
    LATER_ID,
    ONE_HOUR,
    OPERATOR_CORRELATION_ID,
    ORIGINAL_ID,
    RATES,
    RATES_CONTRACT,
    RollbackScene,
    rollback_event_for,
    rollback_id_of,
    rollback_record_for,
)

MODES = (TableMode.ACTIVE, TableMode.SHADOW)


def incompressible_parameters() -> dict[str, str]:
    noise = "".join(
        hashlib.sha256(str(index).encode()).hexdigest() for index in range(12000)
    )

    return {"noise": noise}


class TestRollbackChangeId:
    def test_is_the_hash_of_the_table_and_the_change_id(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        assert rollback_change_id(change) == rollback_id_of(change)

    def test_differs_from_the_id_of_the_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        assert rollback_change_id(change) != change.id

    def test_differs_between_changes(self) -> None:
        scene = RollbackScene()
        first = scene.evolve(ORIGINAL_ID)
        second = scene.seed_change(LATER_ID, ChangeStatus.APPLIED)

        assert rollback_change_id(first) != rollback_change_id(second)

    def test_differs_between_tables_with_the_same_change_id(self) -> None:
        scene = RollbackScene()
        inventory_change = scene.evolve(ORIGINAL_ID)
        rates_change = scene.seed_change(ORIGINAL_ID, ChangeStatus.APPLIED, table=RATES)

        assert rollback_change_id(inventory_change) != rollback_change_id(rates_change)


class TestStagedRollbackRecord:
    def test_is_written_before_the_catalog_is_touched(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        scene.catalog.crash_before_restore = True

        scene.interrupted_apply(change.id)

        assert scene.rollback_of(change) == rollback_record_for(
            change, before, ChangeStatus.APPLYING, scene.clock.now()
        )
        assert scene.current() == before

    def test_leaves_the_original_applied_while_the_rollback_is_in_flight(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.crash_before_restore = True

        scene.interrupted_apply(change.id)

        assert scene.find(change.id) == change

    def test_holds_the_schema_that_is_being_rolled_back(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.crash_before_restore = True

        scene.interrupted_apply(change.id)

        staged = scene.rollback_of(change)
        assert staged is not None
        assert staged.observed_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()
        assert staged.previous_snapshot == InlineSnapshot.of(scene.current().snapshot)

    def test_archives_a_snapshot_that_is_too_large_to_keep_inline(self) -> None:
        scene = RollbackScene(parameters=incompressible_parameters())
        change = scene.evolve()
        before = scene.current()
        scene.catalog.crash_before_restore = True

        scene.interrupted_apply(change.id)

        staged = scene.rollback_of(change)
        assert staged is not None
        assert isinstance(staged.previous_snapshot, ArchivedSnapshot)
        archived = scene.lake.archive.get(staged.previous_snapshot.uri)
        assert archived.decode() == before.snapshot

    def test_is_not_written_when_the_staging_write_itself_fails(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        before = scene.current()
        scene.state.crash_before_recording(
            rollback_id_of(change), ChangeStatus.APPLYING
        )

        scene.interrupted_apply(change.id)

        assert scene.catalog.restore_calls == 0
        assert scene.sink.published == ()
        assert scene.current() == before


class TestFreshApplyOrdering:
    def test_stages_restores_publishes_then_finalizes_in_that_order(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        rollback_id = rollback_id_of(change)
        event_id = scene.event_id_of(change)
        scene.journal.clear()

        scene.apply(change.id)

        assert scene.journal.entries == [
            f"add:{rollback_id}:applying",
            "restore",
            f"publish:{event_id}",
            f"record:{rollback_id}:applied",
            f"record:{change.id}:rolled_back",
        ]

    def test_finalizes_the_rollback_record_and_the_original(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        started_at = scene.clock.now()

        scene.apply(change.id)

        assert scene.rollback_of(change) == rollback_record_for(
            change, before, ChangeStatus.APPLIED, started_at
        )
        assert scene.find(change.id) == change.with_status(ChangeStatus.ROLLED_BACK)

    def test_keeps_exactly_one_record_per_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        scene.apply(change.id)

        assert scene.row_ids() == sorted([change.id, rollback_id_of(change)])

    def test_returns_the_plan_with_the_table_as_it_was_before_the_restore(
        self,
    ) -> None:
        scene = RollbackScene()
        original_snapshot = scene.current().snapshot
        change = scene.evolve()
        before = scene.current()

        applied = scene.apply(change.id)

        assert applied.table == before
        assert applied.change == change
        assert applied.snapshot == original_snapshot
        assert scene.current().schema == INVENTORY_SCHEMA


class TestOperatorEvent:
    def test_publishes_exactly_one_event_describing_the_rollback(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        started_at = scene.clock.now()

        scene.apply(change.id)

        expected = rollback_event_for(change, before, scene.current(), started_at)
        assert scene.sink.published == (scene.envelope_of(expected),)

    def test_describes_the_schema_before_and_after_the_rollback(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        scene.apply(change.id)

        (envelope,) = scene.sink.published
        assert envelope.detail["previousFingerprint"] == (
            INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert envelope.detail["fingerprint"] == INVENTORY_SCHEMA.fingerprint()

    def test_names_the_rollback_record_and_the_rollback_cause(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        scene.apply(change.id)

        (envelope,) = scene.sink.published
        assert envelope.detail["changeId"] == rollback_id_of(change)
        assert envelope.detail["cause"] == "rollback"
        assert envelope.id == scene.event_id_of(change)

    def test_comes_from_an_operator(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        scene.apply(change.id)

        (envelope,) = scene.sink.published
        assert envelope.origin is EventOrigin.OPERATOR

    @pytest.mark.parametrize("mode", MODES)
    def test_carries_the_mode_of_the_table(self, mode: TableMode) -> None:
        scene = RollbackScene(table_contract(mode=mode))
        change = scene.evolve()

        scene.apply(change.id)

        (envelope,) = scene.sink.published
        assert envelope.mode is mode

    @pytest.mark.parametrize("correlation_id", [OPERATOR_CORRELATION_ID, "session-9"])
    def test_carries_the_correlation_id_of_the_operator(
        self, correlation_id: str
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        scene.apply(change.id, correlation_id)

        (envelope,) = scene.sink.published
        assert envelope.correlation_id == correlation_id

    def test_occurred_when_the_rollback_record_was_staged(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        staged_at = scene.clock.now()
        scene.catalog.after_restore = lambda: scene.clock.advance(FIVE_MINUTES)

        scene.apply(change.id)

        (envelope,) = scene.sink.published
        assert envelope.occurred_at == staged_at
        staged = scene.rollback_of(change)
        assert staged is not None
        assert staged.created_at == staged_at

    def test_is_not_published_when_the_restore_fails(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.crash_before_restore = True

        scene.interrupted_apply(change.id)

        assert scene.sink.published == ()


class TestRollbacksOfOtherTables:
    def test_leave_the_other_tables_changes_alone(self) -> None:
        scene = RollbackScene(configured=(CONTRACT, RATES_CONTRACT))
        change = scene.evolve()
        rates_change = scene.seed_change(ORIGINAL_ID, ChangeStatus.APPLIED, table=RATES)

        scene.apply(change.id)

        assert scene.state.find_change(RATES, ORIGINAL_ID) == rates_change
        assert scene.state.find_change(RATES, rollback_id_of(rates_change)) is None
