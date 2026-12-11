from collections.abc import Callable
from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.ingest import IngestOutcome
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    EventType,
    SchemaChangeCause,
    SchemaChanged,
    SchemaQuarantined,
)
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import FileInspector, InspectionResult
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.catalog import Catalog
from crawlio.ports.state_store import StateStore

from .application_fixtures import (
    ADDITIVE_BOOTSTRAP,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    STRICT,
    Lake,
    table_contract,
)
from .ingest_fixtures import (
    LATER,
    TABLE_REF,
    VALUES,
    FlakyReceipts,
    ScriptedSink,
    ingest_service,
    put_rows,
)
from .schema_committer_fixtures import DelegatingCatalog, RecordingStateStore
from .typed_evidence_fixtures import (
    AUTO_BOOTSTRAP,
    BIGINT,
    INT,
    MANUAL_BOOTSTRAP,
    QUANTITY_ADDED,
    STRING,
    Scene,
    schema_of,
    void_column,
)

ADDITIVE_QUARANTINING_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
AUTO_QUARANTINING_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.AUTO, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
VOID_NOTE = Schema((Column.of("id", "bigint"), void_column("note")))
STRING_NOTE = schema_of(id=BIGINT, note=STRING)
CREATED_FROM_VOID_NOTE = schema_of(id=BIGINT)
NARROW_ID = schema_of(id=INT)
WIDE_ID = schema_of(id=BIGINT)
WITH_QUANTITY = INVENTORY_WITH_QUANTITY
WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)
SAMPLE_ROWS = 3
NOT_APPLYING = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status is not ChangeStatus.APPLYING
]


class RacedStateStore(RecordingStateStore):
    def __init__(self, inner: InMemoryStateStore) -> None:
        super().__init__(inner)
        self._rival: Callable[[], None] | None = None

    def lose_next_add_change_to(self, rival: Callable[[], None]) -> None:
        self._rival = rival

    def add_change(self, change: ChangeRecord) -> bool:
        rival, self._rival = self._rival, None
        if rival is not None:
            rival()

        return super().add_change(change)


class ShiftingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self._after_next_read: Callable[[], None] | None = None

    def shift_after_next_read(self, shift: Callable[[], None]) -> None:
        self._after_next_read = shift

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        table = super().get_table(ref)
        shift, self._after_next_read = self._after_next_read, None
        if shift is not None:
            shift()

        return table


class QuarantineScene(Scene):
    def __init__(self, policy: EvolutionPolicy) -> None:
        super().__init__(policy)
        self.state = RacedStateStore(self.lake.state)
        self.catalog = ShiftingCatalog(self.lake.catalog)
        self.start_new_invocation()

    def worker_over(self, state: StateStore) -> SchemaCommitter:
        owned = OwnedCatalog(self.catalog, DEPLOYMENT)

        return SchemaCommitter(
            owned, TableCache(owned), state, self.lake.archive, self.lake.clock
        )

    def start_new_invocation(self) -> None:
        self.committer = self.worker_over(self.state)

    def commit_in_new_invocation(self, observed: Schema) -> SchemaCommit:
        self.start_new_invocation()

        return self.commit(observed)

    def commit_as_rival(self, *observed: Schema) -> list[SchemaCommit]:
        rival = self.worker_over(self.lake.state)
        results = []
        for schema in observed:
            results.append(rival.commit(self.contract, schema, self.sample))
            self.lake.clock.advance(LATER)

        return results

    def apply_outside_crawlio(self, schema: Schema) -> None:
        self.catalog.update_schema(self.live_table(), schema)

    def live_table(self) -> CatalogTable:
        table = self.table()
        assert table is not None

        return table

    def catalog_writes(self) -> int:
        return self.catalog.create_attempts + self.catalog.update_attempts

    def status_of(self, change_id: str) -> ChangeStatus | None:
        record = self.lake.state.find_change(self.ref, change_id)

        return None if record is None else record.status

    def record_of(self, change_id: str) -> ChangeRecord:
        record = self.lake.state.find_change(self.ref, change_id)
        assert record is not None

        return record


def only_schema_changed(result: SchemaCommit) -> SchemaChanged:
    (event,) = schema_changed_of(result)

    return event


def schema_changed_of(result: SchemaCommit) -> list[SchemaChanged]:
    return [event for event in result.events if isinstance(event, SchemaChanged)]


def quarantines_of(result: SchemaCommit) -> list[SchemaQuarantined]:
    return [event for event in result.events if isinstance(event, SchemaQuarantined)]


def kinds_of(result: SchemaCommit) -> list[type[object]]:
    return [type(event) for event in result.events]


@dataclass(frozen=True, slots=True)
class Interrupted:
    scene: QuarantineScene
    observed: Schema
    original: SchemaChanged
    attempt: SchemaCommit
    catalog_writes: int


def creation_from_void_under(
    policy: EvolutionPolicy,
) -> tuple[QuarantineScene, SchemaChanged]:
    scene = QuarantineScene(policy)
    original = only_schema_changed(scene.commit(VOID_NOTE))
    scene.confirm(scene.commit_in_new_invocation(STRING_NOTE))

    return scene, original


def creation_from_int_under(
    policy: EvolutionPolicy,
) -> tuple[QuarantineScene, SchemaChanged]:
    scene = QuarantineScene(policy)
    original = only_schema_changed(scene.commit(NARROW_ID))
    scene.start_new_invocation()
    scene.apply_outside_crawlio(WIDE_ID)

    return scene, original


def void_then_string(policy: EvolutionPolicy) -> Interrupted:
    scene, original = creation_from_void_under(policy)
    attempt = scene.commit_in_new_invocation(VOID_NOTE)

    return Interrupted(scene, VOID_NOTE, original, attempt, catalog_writes=2)


def int_then_bigint(policy: EvolutionPolicy) -> Interrupted:
    scene, original = creation_from_int_under(policy)
    attempt = scene.commit_in_new_invocation(NARROW_ID)

    return Interrupted(scene, NARROW_ID, original, attempt, catalog_writes=2)


def lost_race_with_later_change(
    policy: EvolutionPolicy,
) -> tuple[Interrupted, SchemaChanged]:
    scene = QuarantineScene(policy)
    scene.create_table(INVENTORY_SCHEMA)
    rival_results: list[SchemaCommit] = []
    scene.state.lose_next_add_change_to(
        lambda: rival_results.extend(
            scene.commit_as_rival(WITH_QUANTITY, WITH_QUANTITY_AND_PRICE)
        )
    )

    attempt = scene.commit(WITH_QUANTITY)

    first, second = rival_results
    interrupted = Interrupted(
        scene, WITH_QUANTITY, only_schema_changed(first), attempt, catalog_writes=2
    )

    return interrupted, only_schema_changed(second)


def lost_race(policy: EvolutionPolicy) -> Interrupted:
    interrupted, _ = lost_race_with_later_change(policy)

    return interrupted


SITUATIONS = [
    pytest.param(
        lambda: void_then_string(ADDITIVE_BOOTSTRAP), id="void-then-string-additive"
    ),
    pytest.param(lambda: void_then_string(AUTO_BOOTSTRAP), id="void-then-string-auto"),
    pytest.param(
        lambda: int_then_bigint(MANUAL_BOOTSTRAP), id="int-then-bigint-manual"
    ),
    pytest.param(
        lambda: int_then_bigint(ADDITIVE_BOOTSTRAP), id="int-then-bigint-additive"
    ),
    pytest.param(lambda: int_then_bigint(AUTO_BOOTSTRAP), id="int-then-bigint-auto"),
    pytest.param(
        lambda: lost_race(ADDITIVE_QUARANTINING_MISSING), id="lost-race-additive"
    ),
    pytest.param(lambda: lost_race(AUTO_QUARANTINING_MISSING), id="lost-race-auto"),
]
CREATIONS = [
    pytest.param(
        lambda: void_then_string(ADDITIVE_BOOTSTRAP),
        CREATED_FROM_VOID_NOTE,
        id="void-then-string",
    ),
    pytest.param(
        lambda: int_then_bigint(ADDITIVE_BOOTSTRAP), NARROW_ID, id="int-then-bigint"
    ),
]


class TestQuarantineRetryAfterAnInterruptedChange:
    @pytest.mark.parametrize("build", SITUATIONS)
    def test_still_quarantines_the_observation(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        assert situation.attempt.decision is CommitDecision.QUARANTINED
        assert situation.attempt.table == situation.scene.table()

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_replays_the_pending_change_ahead_of_the_quarantine(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        assert kinds_of(situation.attempt) == [SchemaChanged, SchemaQuarantined]

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_replays_the_pending_change_under_its_original_event_id(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        resumed = schema_changed_of(situation.attempt)

        assert [event.event_id for event in resumed] == [situation.original.event_id]
        assert [event.change_id for event in resumed] == [situation.original.change_id]

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_replays_the_pending_change_with_its_original_cause(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        resumed = schema_changed_of(situation.attempt)

        assert [event.cause for event in resumed] == [situation.original.cause]
        assert [event.changes for event in resumed] == [situation.original.changes]

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_announces_the_quarantine_under_the_id_of_the_table_it_was_decided_on(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()
        scene = situation.scene

        (quarantine,) = quarantines_of(situation.attempt)

        assert quarantine.change_id == scene.evolution_id(
            situation.observed, scene.live_table()
        )

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_does_not_write_to_the_catalog_again(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        assert situation.scene.catalog_writes() == situation.catalog_writes

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_keeps_the_pending_change_applying_until_delivery_is_confirmed(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        status = situation.scene.status_of(situation.original.change_id)

        assert status is ChangeStatus.APPLYING

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_marks_the_pending_change_applied_once_delivery_is_confirmed(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        situation.scene.confirm(situation.attempt)

        status = situation.scene.status_of(situation.original.change_id)
        assert status is ChangeStatus.APPLIED


class TestQuarantineRedriveOfAnInterruptedChange:
    @pytest.mark.parametrize("build", SITUATIONS)
    def test_replays_the_pending_change_in_a_fresh_invocation(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        redrive = situation.scene.commit_in_new_invocation(situation.observed)

        assert redrive.decision is CommitDecision.QUARANTINED
        assert kinds_of(redrive) == [SchemaChanged, SchemaQuarantined]
        assert [event.event_id for event in schema_changed_of(redrive)] == [
            situation.original.event_id
        ]

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_replays_the_pending_change_in_every_fresh_invocation_until_confirmed(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()
        scene = situation.scene
        scene.commit_in_new_invocation(situation.observed)

        redrive = scene.commit_in_new_invocation(situation.observed)

        assert kinds_of(redrive) == [SchemaChanged, SchemaQuarantined]
        assert scene.catalog_writes() == situation.catalog_writes

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_announces_only_the_quarantine_in_a_fresh_invocation_once_confirmed(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()
        scene = situation.scene
        scene.confirm(situation.attempt)

        redrive = scene.commit_in_new_invocation(situation.observed)

        assert redrive.decision is CommitDecision.QUARANTINED
        assert kinds_of(redrive) == [SchemaQuarantined]
        assert scene.status_of(situation.original.change_id) is ChangeStatus.APPLIED

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_announces_only_the_quarantine_in_the_same_invocation_once_confirmed(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()
        scene = situation.scene
        scene.confirm(situation.attempt)

        repeated = scene.commit(situation.observed)

        assert repeated.decision is CommitDecision.QUARANTINED
        assert kinds_of(repeated) == [SchemaQuarantined]
        assert scene.status_of(situation.original.change_id) is ChangeStatus.APPLIED

    @pytest.mark.parametrize("build", SITUATIONS)
    def test_repeats_the_same_answer_in_the_same_invocation_before_confirmation(
        self, build: Callable[[], Interrupted]
    ) -> None:
        situation = build()

        repeated = situation.scene.commit(situation.observed)

        assert repeated == situation.attempt


class TestQuarantineRetryAfterAnInterruptedCreation:
    @pytest.mark.parametrize(("build", "written"), CREATIONS)
    def test_replays_the_bootstrap_event_of_the_creation(
        self, build: Callable[[], Interrupted], written: Schema
    ) -> None:
        situation = build()
        scene = situation.scene

        (resumed,) = schema_changed_of(situation.attempt)

        assert resumed.cause is SchemaChangeCause.BOOTSTRAP
        assert (
            resumed.event_id
            == scene.bootstrap_event(situation.observed, written).event_id
        )

    @pytest.mark.parametrize(("build", "written"), CREATIONS)
    def test_replays_the_bootstrap_for_the_columns_the_table_was_created_with(
        self, build: Callable[[], Interrupted], written: Schema
    ) -> None:
        situation = build()
        scene = situation.scene

        (resumed,) = schema_changed_of(situation.attempt)

        assert (
            resumed.changes
            == scene.bootstrap_event(situation.observed, written).changes
        )

    @pytest.mark.parametrize(
        "policy",
        [
            pytest.param(ADDITIVE_BOOTSTRAP, id="additive"),
            pytest.param(AUTO_BOOTSTRAP, id="auto"),
        ],
    )
    def test_never_creates_the_table_again(self, policy: EvolutionPolicy) -> None:
        situation = void_then_string(policy)

        assert situation.scene.catalog.create_attempts == 1

    @pytest.mark.parametrize("status", NOT_APPLYING)
    def test_does_not_replay_a_creation_that_is_no_longer_applying(
        self, status: ChangeStatus
    ) -> None:
        scene, original = creation_from_void_under(ADDITIVE_BOOTSTRAP)
        record = scene.record_of(original.change_id)
        scene.lake.state.record_change(replace(record, status=status))

        retried = scene.commit_in_new_invocation(VOID_NOTE)

        assert retried.decision is CommitDecision.QUARANTINED
        assert kinds_of(retried) == [SchemaQuarantined]
        assert scene.status_of(original.change_id) is status


class TestQuarantineRetryAfterALostRace:
    def test_leaves_the_rivals_later_change_applying(self) -> None:
        situation, later = lost_race_with_later_change(ADDITIVE_QUARANTINING_MISSING)
        scene = situation.scene

        scene.confirm(situation.attempt)

        assert scene.status_of(later.change_id) is ChangeStatus.APPLYING

    def test_marks_only_the_interrupted_change_applied_once_delivery_is_confirmed(
        self,
    ) -> None:
        situation, _ = lost_race_with_later_change(ADDITIVE_QUARANTINING_MISSING)
        scene = situation.scene

        scene.confirm(situation.attempt)

        assert scene.status_of(situation.original.change_id) is ChangeStatus.APPLIED

    def test_does_not_replay_the_rivals_later_change(self) -> None:
        situation, later = lost_race_with_later_change(ADDITIVE_QUARANTINING_MISSING)

        replayed = [event.event_id for event in schema_changed_of(situation.attempt)]

        assert later.event_id not in replayed

    def test_loses_the_write_ahead_race_exactly_once(self) -> None:
        situation = lost_race(ADDITIVE_QUARANTINING_MISSING)

        assert situation.scene.state.writes.count("add_change") == 2

    def test_quarantines_against_the_table_the_rival_left_behind(self) -> None:
        situation = lost_race(ADDITIVE_QUARANTINING_MISSING)

        assert situation.attempt.table == situation.scene.table()
        assert situation.scene.live_table().schema == WITH_QUANTITY_AND_PRICE


class TestQuarantineRetryKeepsTheDeliveryRules:
    def test_does_not_replay_a_pending_change_the_catalog_never_took(self) -> None:
        scene = QuarantineScene(STRICT)
        before = scene.create_table(INVENTORY_SCHEMA)
        pending = scene.applying_evolution(
            WITH_QUANTITY, before, (QUANTITY_ADDED,), WITH_QUANTITY
        )
        scene.lake.state.record_change(pending)

        result = scene.commit(WITH_QUANTITY)

        assert result.decision is CommitDecision.QUARANTINED
        assert kinds_of(result) == [SchemaQuarantined]

    def test_marks_a_pending_change_the_catalog_never_took_superseded(self) -> None:
        scene = QuarantineScene(STRICT)
        before = scene.create_table(INVENTORY_SCHEMA)
        pending = scene.applying_evolution(
            WITH_QUANTITY, before, (QUANTITY_ADDED,), WITH_QUANTITY
        )
        scene.lake.state.record_change(pending)

        scene.commit(WITH_QUANTITY)

        assert scene.status_of(pending.id) is ChangeStatus.SUPERSEDED

    def test_keeps_a_superseded_change_superseded_when_delivery_is_confirmed(
        self,
    ) -> None:
        scene = QuarantineScene(STRICT)
        before = scene.create_table(INVENTORY_SCHEMA)
        pending = scene.applying_evolution(
            WITH_QUANTITY, before, (QUANTITY_ADDED,), WITH_QUANTITY
        )
        scene.lake.state.record_change(pending)
        result = scene.commit(WITH_QUANTITY)

        scene.confirm(result)

        assert scene.status_of(pending.id) is ChangeStatus.SUPERSEDED

    def test_does_not_replay_a_superseded_change_in_a_later_invocation(self) -> None:
        scene = QuarantineScene(STRICT)
        before = scene.create_table(INVENTORY_SCHEMA)
        pending = scene.applying_evolution(
            WITH_QUANTITY, before, (QUANTITY_ADDED,), WITH_QUANTITY
        )
        scene.lake.state.record_change(pending)
        scene.commit(WITH_QUANTITY)

        again = scene.commit_in_new_invocation(WITH_QUANTITY)

        assert kinds_of(again) == [SchemaQuarantined]
        assert scene.status_of(pending.id) is ChangeStatus.SUPERSEDED

    def test_replays_a_pending_change_instead_when_the_table_moved_under_the_decision(
        self,
    ) -> None:
        situation, _ = lost_race_with_later_change(ADDITIVE_QUARANTINING_MISSING)
        scene = situation.scene
        scene.start_new_invocation()
        table = scene.live_table()
        scene.catalog.shift_after_next_read(
            lambda: scene.lake.catalog.update_schema(table, WITH_QUANTITY)
        )

        result = scene.commit(WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert kinds_of(result) == [SchemaChanged]
        assert result.table == scene.table()

    def test_never_announces_a_quarantine_decided_on_a_table_that_has_since_moved(
        self,
    ) -> None:
        situation, _ = lost_race_with_later_change(ADDITIVE_QUARANTINING_MISSING)
        scene = situation.scene
        scene.start_new_invocation()
        table = scene.live_table()
        scene.catalog.shift_after_next_read(
            lambda: scene.lake.catalog.update_schema(table, WITH_QUANTITY)
        )

        result = scene.commit(WITH_QUANTITY)

        assert quarantines_of(result) == []

    def test_replays_only_the_newest_of_several_pending_changes(self) -> None:
        situation = lost_race(ADDITIVE_QUARANTINING_MISSING)
        scene = situation.scene
        newest = scene.record_of(situation.original.change_id)
        older = replace(newest, id="older-change", created_at=NOW - (LATER * 2))
        scene.lake.state.record_change(older)

        redrive = scene.commit_in_new_invocation(WITH_QUANTITY)

        assert kinds_of(redrive) == [SchemaChanged, SchemaQuarantined]
        assert [event.event_id for event in schema_changed_of(redrive)] == [
            situation.original.event_id
        ]
        assert scene.status_of("older-change") is ChangeStatus.APPLYING


class SwitchableInspector:
    def __init__(self, observed: Callable[[], Schema]) -> None:
        self._observed = observed

    def inspect(self, source: ByteSource) -> InspectionResult:
        return InspectionResult(self._observed(), RecordCount.exact(SAMPLE_ROWS))


class SwitchableInspectors(InspectorFactory):
    def __init__(self, schema: Schema) -> None:
        super().__init__(PyArrowFooterDecoder())
        self.schema = schema

    def for_contract(self, contract: TableContract) -> FileInspector:
        return SwitchableInspector(lambda: self.schema)


class InterruptedCreationIngest:
    def __init__(self, policy: EvolutionPolicy, first: Schema) -> None:
        self.contract = table_contract(evolution=policy)
        self.lake = Lake.create()
        self.inspectors = SwitchableInspectors(first)
        self.receipts = FlakyReceipts(self.lake.receipts)
        self.sink = ScriptedSink()
        self.first_file = put_rows(self.lake, self.contract, VALUES, "part-0.parquet")
        self.later_file = put_rows(self.lake, self.contract, VALUES, "part-1.parquet")
        self.service = ingest_service(
            self.lake,
            self.contract,
            sink=self.sink,
            receipts=self.receipts,
            inspectors=self.inspectors,
        )

    def lose_the_creation_delivery(self) -> IngestOutcome:
        self.receipts.fail(
            "stage", self.first_file, RuntimeError("receipt store is down")
        )
        event = self.lake.created(self.first_file)

        return self.service.handle_batch([event])[event]

    def ingest_later_file(self, observed: Schema) -> IngestOutcome:
        self.inspectors.schema = observed
        event = self.lake.created(self.later_file)

        return self.service.handle_batch([event])[event]

    def widen_outside_crawlio(self, schema: Schema) -> None:
        table = self.lake.table(self.contract)
        assert table is not None
        self.lake.catalog.update_schema(table, schema)

    def pending_creation(self) -> ChangeRecord:
        (record,) = self.lake.state.changes(TABLE_REF, ChangeStatus.APPLYING)

        return record

    def pending_creation_event_id(self) -> str:
        table = self.lake.table(self.contract)
        assert table is not None

        return SchemaChanged.bootstrap(
            TABLE_REF,
            self.pending_creation().id,
            table.schema,
            table.schema.fingerprint(),
            NOW,
        ).event_id

    def redeliver_first_file(self, observed: Schema) -> IngestOutcome:
        self.receipts.recover()
        self.lake.clock.advance(LATER)
        self.inspectors.schema = observed
        event = self.lake.created(self.first_file, "message-2")

        return self.service.handle_batch([event])[event]

    def schema_changed_ids(self) -> list[str]:
        return [
            envelope.id
            for envelope in self.sink.accepted
            if envelope.type is EventType.SCHEMA_CHANGED
        ]

    def published_types(self) -> list[EventType]:
        return [envelope.type for envelope in self.sink.accepted]

    def quarantined_receipts(self) -> int:
        return len(
            list(
                self.lake.receipts.receipts_for_table(
                    TABLE_REF, ReceiptStatus.QUARANTINED
                )
            )
        )

    def status_of(self, change_id: str) -> ChangeStatus | None:
        record = self.lake.state.find_change(TABLE_REF, change_id)

        return None if record is None else record.status


def void_creation_then_string_file() -> InterruptedCreationIngest:
    ingest = InterruptedCreationIngest(ADDITIVE_BOOTSTRAP, VOID_NOTE)
    assert ingest.lose_the_creation_delivery() is IngestOutcome.RETRY
    assert ingest.ingest_later_file(STRING_NOTE) is IngestOutcome.REGISTERED

    return ingest


def int_creation_then_widened_table() -> InterruptedCreationIngest:
    ingest = InterruptedCreationIngest(ADDITIVE_BOOTSTRAP, NARROW_ID)
    assert ingest.lose_the_creation_delivery() is IngestOutcome.RETRY
    assert ingest.ingest_later_file(WIDE_ID) is IngestOutcome.REGISTERED
    ingest.widen_outside_crawlio(WIDE_ID)

    return ingest


INTERRUPTED_CREATIONS_IN_INGEST = [
    pytest.param(void_creation_then_string_file, VOID_NOTE, id="void-then-string"),
    pytest.param(int_creation_then_widened_table, NARROW_ID, id="int-then-bigint"),
]


class TestIngestOfAQuarantinedRetryAfterAnInterruptedCreation:
    @pytest.mark.parametrize(("build", "first"), INTERRUPTED_CREATIONS_IN_INGEST)
    def test_quarantines_the_redelivered_file(
        self, build: Callable[[], InterruptedCreationIngest], first: Schema
    ) -> None:
        ingest = build()

        outcome = ingest.redeliver_first_file(first)

        assert outcome is IngestOutcome.QUARANTINED
        assert ingest.quarantined_receipts() == 1

    @pytest.mark.parametrize(("build", "first"), INTERRUPTED_CREATIONS_IN_INGEST)
    def test_publishes_the_pending_creation_event_exactly_once(
        self, build: Callable[[], InterruptedCreationIngest], first: Schema
    ) -> None:
        ingest = build()
        pending_event_id = ingest.pending_creation_event_id()

        ingest.redeliver_first_file(first)

        assert ingest.schema_changed_ids().count(pending_event_id) == 1

    @pytest.mark.parametrize(("build", "first"), INTERRUPTED_CREATIONS_IN_INGEST)
    def test_confirms_the_creation_once_its_event_is_published(
        self, build: Callable[[], InterruptedCreationIngest], first: Schema
    ) -> None:
        ingest = build()
        pending = ingest.pending_creation()

        ingest.redeliver_first_file(first)

        assert ingest.status_of(pending.id) is ChangeStatus.APPLIED

    @pytest.mark.parametrize(("build", "first"), INTERRUPTED_CREATIONS_IN_INGEST)
    def test_publishes_the_quarantine_after_the_creation_event(
        self, build: Callable[[], InterruptedCreationIngest], first: Schema
    ) -> None:
        ingest = build()
        published_before = len(ingest.published_types())

        ingest.redeliver_first_file(first)

        published = ingest.published_types()[published_before:]
        assert EventType.SCHEMA_QUARANTINED in published
        assert EventType.SCHEMA_CHANGED in published
        assert published.index(EventType.SCHEMA_CHANGED) < published.index(
            EventType.SCHEMA_QUARANTINED
        )

    @pytest.mark.parametrize(("build", "first"), INTERRUPTED_CREATIONS_IN_INGEST)
    def test_does_not_publish_the_creation_event_again_for_another_redelivery(
        self, build: Callable[[], InterruptedCreationIngest], first: Schema
    ) -> None:
        ingest = build()
        pending_event_id = ingest.pending_creation_event_id()
        ingest.redeliver_first_file(first)

        ingest.redeliver_first_file(first)

        assert ingest.schema_changed_ids().count(pending_event_id) == 1

    @pytest.mark.parametrize(("build", "first"), INTERRUPTED_CREATIONS_IN_INGEST)
    def test_replays_a_creation_event_the_sink_refused_under_the_same_id(
        self, build: Callable[[], InterruptedCreationIngest], first: Schema
    ) -> None:
        ingest = build()
        pending = ingest.pending_creation()
        pending_event_id = ingest.pending_creation_event_id()
        ingest.sink.rejected_types = {EventType.SCHEMA_CHANGED}
        refused = ingest.redeliver_first_file(first)
        ingest.sink.recover()

        redelivered = ingest.redeliver_first_file(first)

        offered = [
            envelope.id
            for attempt in ingest.sink.attempts
            for envelope in attempt
            if envelope.type is EventType.SCHEMA_CHANGED
        ]
        assert refused is IngestOutcome.RETRY
        assert redelivered is IngestOutcome.QUARANTINED
        assert offered.count(pending_event_id) == 2
        assert ingest.status_of(pending.id) is ChangeStatus.APPLIED
