from collections.abc import Callable

import pytest
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .provenance_fixtures import (
    crash_after_restoring,
    crash_before_restoring,
    external_write,
    operator_provenance,
    overwrite_stamp,
    provenance_of_envelope,
    rollback_envelopes,
    staged_rollback_for,
    stamped_evolve,
)
from .rollback_fixtures import (
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    ONE_HOUR,
    OPERATOR_CORRELATION_ID,
    RollbackScene,
    rollback_id_of,
)

SECOND_CORRELATION_ID = "operator-session-8"
Interruption = Callable[[RollbackScene, str], None]
MODES = (TableMode.ACTIVE, TableMode.SHADOW)
UNKNOWN_STAMPS = [
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param("  ", id="blank"),
]


class TestTheStagedRollbackRecord:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.original = stamped_evolve(self.scene)
        self.scene.clock.advance(ONE_HOUR)
        self.before = self.scene.current()
        crash_before_restoring(self.scene, self.original.id)
        staged = self.scene.rollback_of(self.original)
        assert staged is not None
        self.staged = staged

    def test_is_the_rollback_record_with_its_provenance_and_fingerprints(
        self,
    ) -> None:
        assert self.staged == staged_rollback_for(
            self.scene,
            self.original,
            self.before,
            ChangeStatus.APPLYING,
            self.scene.clock.now(),
        )

    def test_carries_the_operator_provenance_of_the_first_apply(self) -> None:
        assert self.staged.provenance == operator_provenance(
            self.scene.contract, OPERATOR_CORRELATION_ID
        )

    def test_carries_the_stamp_of_the_table_when_it_was_staged(self) -> None:
        assert self.staged.base_change_id == self.original.id
        assert self.staged.base_change_id == self.before.change_id

    def test_carries_the_fingerprint_of_the_table_when_it_was_staged(self) -> None:
        assert self.staged.base_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()

    def test_targets_the_fingerprint_the_original_change_started_from(self) -> None:
        assert self.original.base_fingerprint == INVENTORY_SCHEMA.fingerprint()
        assert self.staged.target_fingerprint == INVENTORY_SCHEMA.fingerprint()

    def test_keeps_all_of_it_once_the_rollback_is_complete(self) -> None:
        completed_at = self.scene.clock.now()

        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        assert self.scene.rollback_of(self.original) == staged_rollback_for(
            self.scene,
            self.original,
            self.before,
            ChangeStatus.APPLIED,
            completed_at,
        )


class TestTheStagedRollbackRecordOfATableInAMode:
    @pytest.mark.parametrize("mode", MODES)
    def test_carries_the_mode_of_the_table_in_its_provenance(
        self, mode: TableMode
    ) -> None:
        scene = RollbackScene(table_contract(mode=mode))
        original = stamped_evolve(scene)

        crash_before_restoring(scene, original.id)

        staged = scene.rollback_of(original)
        assert staged is not None
        assert staged.provenance is not None
        assert staged.provenance.mode is mode
        assert staged.provenance.origin is EventOrigin.OPERATOR


class TestTheStagedRollbackRecordOfATableWithoutAUsableStamp:
    @pytest.mark.parametrize("stamp", UNKNOWN_STAMPS)
    def test_has_no_base_change_id_but_keeps_the_fingerprints(
        self, stamp: str | None
    ) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        overwrite_stamp(scene, stamp)
        scene.clock.advance(ONE_HOUR)
        before = scene.current()

        crash_before_restoring(scene, original.id)

        staged = scene.rollback_of(original)
        assert staged is not None
        assert staged.base_change_id is None
        assert staged.base_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()
        assert staged == staged_rollback_for(
            scene, original, before, ChangeStatus.APPLYING, scene.clock.now()
        )


class TestTheStagedRollbackRecordOfAnOriginalWithoutAFingerprint:
    def test_has_no_target_fingerprint(self) -> None:
        scene = RollbackScene()
        original = scene.evolve()
        assert original.base_fingerprint is None

        crash_before_restoring(scene, original.id)

        staged = scene.rollback_of(original)
        assert staged is not None
        assert staged.target_fingerprint is None
        assert staged.base_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()
        assert staged.base_change_id is None

    def test_delivers_the_fingerprint_of_the_restored_table(self) -> None:
        scene = RollbackScene()
        original = scene.evolve()
        crash_after_restoring(scene, original.id)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert envelope.detail["fingerprint"] == INVENTORY_SCHEMA.fingerprint()


class TestDeliveryOfAStagedRollback:
    @pytest.mark.parametrize(
        "interruption",
        [crash_before_restoring, crash_after_restoring],
        ids=["staged-only", "restored"],
    )
    def test_uses_the_provenance_of_the_first_apply_on_a_later_apply(
        self, interruption: Interruption
    ) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        scene.clock.advance(ONE_HOUR)
        interruption(scene, original.id)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert provenance_of_envelope(envelope) == operator_provenance(
            scene.contract, OPERATOR_CORRELATION_ID
        )

    @pytest.mark.parametrize("mode", MODES)
    def test_keeps_the_mode_of_the_table(self, mode: TableMode) -> None:
        scene = RollbackScene(table_contract(mode=mode))
        original = stamped_evolve(scene)
        crash_after_restoring(scene, original.id)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert envelope.mode is mode
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == OPERATOR_CORRELATION_ID

    def test_uses_the_correlation_id_of_a_single_apply(self) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert provenance_of_envelope(envelope) == operator_provenance(
            scene.contract, SECOND_CORRELATION_ID
        )

    def test_describes_the_rollback_with_the_staged_fingerprints(self) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        crash_after_restoring(scene, original.id)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert envelope.id == scene.event_id_of(original)
        assert envelope.detail["changeId"] == rollback_id_of(original)
        assert envelope.detail["previousFingerprint"] == (
            INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert envelope.detail["fingerprint"] == INVENTORY_SCHEMA.fingerprint()


class TestDeliveryOfARollbackCompletedOverAnExternalWrite:
    @pytest.mark.parametrize("stamp", UNKNOWN_STAMPS)
    def test_publishes_the_fingerprint_the_rollback_targeted(
        self, stamp: str | None
    ) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        scene.clock.advance(ONE_HOUR)
        crash_before_restoring(scene, original.id)
        external = external_write(scene, INVENTORY_WITH_QUANTITY_AND_PRICE, stamp)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert external.schema.fingerprint() != INVENTORY_SCHEMA.fingerprint()
        assert envelope.detail["fingerprint"] == INVENTORY_SCHEMA.fingerprint()
        assert envelope.detail["previousFingerprint"] == (
            INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert provenance_of_envelope(envelope) == operator_provenance(
            scene.contract, OPERATOR_CORRELATION_ID
        )
