from collections import Counter
from collections.abc import Callable
from decimal import Decimal

import pyarrow as pa
import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshError,
    RefreshFileOutcome,
    RefreshLatest,
    RefreshPlan,
)
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import EventType
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, ReceiptStatus
from crawlio.ports.catalog import Catalog, CatalogConflict

from .application_fixtures import ADDITIVE, parquet_bytes, table_contract
from .refresh_fixtures import (
    CountingCatalog,
    OwnershipTakenCatalog,
    RefreshScene,
    VanishingCatalog,
    outcomes_of,
)
from .schema_committer_fixtures import RivalWinsCatalog

BLOCKED = RefreshFileOutcome.BLOCKED
MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED

INT = pa.int32()
VOID = pa.null()
TEXT = pa.string()

SPARK_4_ADDITIVE = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=ReaderSet((Reader.SPARK_4,))
)
ADDITIVE_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)

ID_ONLY = Schema((Column.of("id", "bigint"),))
ID_WITH_NOTES = ID_ONLY.with_columns((Column.of("notes", "string"),))
ID_WITH_QUANTITY = ID_ONLY.with_columns((Column.of("q", "int"),))
ID_WITH_QUANTITY_AND_ROW = ID_WITH_QUANTITY.with_columns((Column.of("r", "int"),))
ID_WITH_ROW = ID_ONLY.with_columns((Column.of("r", "int"),))
ID_WITH_DECIMAL_AND_EXTRA = ID_ONLY.with_columns(
    (Column.of("q", "decimal(10,4)"), Column.of("extra", "int"))
)
ID_WITH_TWO_DECIMALS = ID_ONLY.with_columns(
    (Column.of("p", "decimal(10,4)"), Column.of("q", "decimal(10,4)"))
)


def decimal_of(precision: int, scale: int) -> pa.DataType:
    return pa.decimal128(precision, scale)


def value_of(kind: pa.DataType) -> object:
    if pa.types.is_null(kind):
        return None
    if pa.types.is_decimal(kind):
        return Decimal(1)
    if pa.types.is_string(kind):
        return "x"

    return 1


def file_with(**kinds: pa.DataType) -> bytes:
    fields = [pa.field("id", pa.int64())]
    columns: dict[str, list[object]] = {"id": [1]}
    for name, kind in kinds.items():
        fields.append(pa.field(name, kind))
        columns[name] = [value_of(kind)]

    return parquet_bytes(columns, pa.schema(fields))


def new_scene(policy: EvolutionPolicy = ADDITIVE) -> RefreshScene:
    return RefreshScene(table_contract(evolution=policy), schema=ID_ONLY)


def blocked_versions_of(plan: RefreshPlan) -> list[ObjectVersion]:
    return [file.version for file in plan.files if file.outcome is BLOCKED]


def reasons_of(plan: RefreshPlan) -> list[str | None]:
    return [file.reason for file in plan.files]


def files_naming_themselves(plan: RefreshPlan) -> list[ObjectVersion]:
    return [
        file.version
        for file in plan.files
        if file.reason is not None and file.version.key.uri in file.reason
    ]


def settled_outcomes_of(plan: RefreshPlan) -> list[RefreshFileOutcome]:
    return [
        UNCHANGED if outcome is MERGED else outcome for outcome in outcomes_of(plan)
    ]


def landed_change(scene: RefreshScene) -> ChangeRecord:
    change_id = scene.table().change_id
    assert change_id is not None
    landed = scene.lake.state.find_change(scene.ref, change_id)
    assert landed is not None

    return landed


def changes_with(scene: RefreshScene, status: ChangeStatus) -> list[ChangeRecord]:
    return [change for change in scene.changes() if change.status is status]


def decimal_scene() -> tuple[RefreshScene, list[ObjectVersion]]:
    scene = new_scene(SPARK_4_ADDITIVE)
    files = [
        scene.put("prefix.parquet", file_with(q=decimal_of(8, 4))),
        scene.put("middle.parquet", file_with(q=decimal_of(8, 2), extra=INT)),
        scene.put("widest.parquet", file_with(q=decimal_of(10, 4))),
    ]

    return scene, files


def chain_scene() -> tuple[RefreshScene, list[ObjectVersion]]:
    scene = new_scene(SPARK_4_ADDITIVE)
    files = [
        scene.put("base.parquet", file_with(p=decimal_of(8, 4), q=decimal_of(8, 4))),
        scene.put("waits-for-second.parquet", file_with(q=decimal_of(8, 2))),
        scene.put(
            "waits-for-third.parquet",
            file_with(p=decimal_of(8, 2), q=decimal_of(10, 4)),
        ),
        scene.put("widens-first.parquet", file_with(p=decimal_of(10, 4))),
    ]

    return scene, files


def breaking_scene() -> tuple[RefreshScene, list[ObjectVersion]]:
    scene = new_scene(SPARK_4_ADDITIVE)
    files = [
        scene.put("voided.parquet", file_with(q=decimal_of(8, 4), z=VOID)),
        scene.put("breaker.parquet", file_with(q=decimal_of(8, 2), z=INT)),
        scene.put("widest.parquet", file_with(q=decimal_of(10, 4))),
    ]

    return scene, files


def conflicting_scene() -> tuple[RefreshScene, list[ObjectVersion]]:
    scene = new_scene(SPARK_4_ADDITIVE)
    files = [
        scene.put("decimal.parquet", file_with(q=decimal_of(8, 4))),
        scene.put("text.parquet", file_with(q=TEXT, extra=INT)),
    ]

    return scene, files


def cycle_scene() -> tuple[RefreshScene, list[ObjectVersion]]:
    scene = new_scene()
    files = [
        scene.put("first.parquet", file_with(weight=INT, quantity=VOID)),
        scene.put("second.parquet", file_with(quantity=INT, price=VOID)),
        scene.put("third.parquet", file_with(price=INT, weight=VOID)),
    ]

    return scene, files


def reversed_decimal_scene() -> tuple[RefreshScene, list[ObjectVersion]]:
    scene, files = decimal_scene()

    return scene, files[::-1]


SCENES = [
    pytest.param(decimal_scene, id="decimal-readable-under-the-final-type"),
    pytest.param(reversed_decimal_scene, id="decimal-in-reverse-order"),
    pytest.param(chain_scene, id="admission-needs-a-second-pass"),
    pytest.param(conflicting_scene, id="unreadable-under-any-target"),
    pytest.param(cycle_scene, id="cyclic-blocking"),
]


class TestAFileReadableUnderTheFinalTypeIsNotExcluded:
    def setup_method(self) -> None:
        self.scene, files = decimal_scene()
        [self.prefix, self.middle, self.widest] = files
        self.source = self.scene.from_files(self.prefix, self.middle, self.widest)

    def seed_receipts_in_plan_order(self) -> None:
        for version in (self.prefix, self.middle, self.widest):
            self.scene.seed_receipt(version, ReceiptStatus.COMMITTED)

    def test_blocks_none_of_the_three_files(self) -> None:
        plan = self.scene.plan(self.source)

        assert blocked_versions_of(plan) == []
        assert [file.merges for file in plan.files] == [True, True, True]

    def test_targets_the_widest_type_and_the_column_only_the_middle_file_adds(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        assert plan.target == ID_WITH_DECIMAL_AND_EXTRA

    def test_reports_the_same_outcomes_when_it_applies(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == outcomes_of(planned)
        assert result.plan.target == planned.target

    def test_commits_the_target_the_plan_reported(self) -> None:
        planned = self.scene.plan(self.source)

        self.scene.apply(self.source)

        assert self.scene.table().schema == planned.target

    def test_adds_nothing_when_it_replans_immediately_after_the_apply(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert not replanned.changes_schema
        assert outcomes_of(replanned) == settled_outcomes_of(planned)

    def test_plans_the_same_selection_for_a_latest_selection(self) -> None:
        self.seed_receipts_in_plan_order()
        planned = self.scene.plan(self.source)

        latest = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(latest) == outcomes_of(planned)
        assert latest.target == ID_WITH_DECIMAL_AND_EXTRA

    def test_keeps_the_selection_when_a_rival_wins_the_first_compare_and_swap(
        self,
    ) -> None:
        self.scene.use_catalog(RivalWinsCatalog(self.scene.lake.catalog, ID_WITH_NOTES))

        result = self.scene.apply(self.source)

        assert blocked_versions_of(result.plan) == []
        assert self.scene.table().schema == ID_WITH_NOTES.with_columns(
            ID_WITH_DECIMAL_AND_EXTRA.columns[1:]
        )

    def test_keeps_the_selection_when_the_files_arrive_widest_first(self) -> None:
        reordered = self.scene.from_files(self.widest, self.middle, self.prefix)

        plan = self.scene.plan(reordered)

        assert blocked_versions_of(plan) == []
        assert plan.target == ID_WITH_DECIMAL_AND_EXTRA


class TestAdmissionRepeatsUntilAFullPassAdmitsNothing:
    def setup_method(self) -> None:
        self.scene, files = chain_scene()
        [self.base, self.second, self.third, self.fourth] = files
        self.source = self.scene.from_files(*files)

    def test_admits_a_file_that_only_a_later_pass_makes_readable(self) -> None:
        plan = self.scene.plan(self.source)

        assert blocked_versions_of(plan) == []
        assert [file.merges for file in plan.files] == [True] * 4

    def test_targets_the_widest_type_of_every_column(self) -> None:
        plan = self.scene.plan(self.source)

        assert plan.target == ID_WITH_TWO_DECIMALS

    def test_reports_the_same_outcomes_when_it_applies(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == outcomes_of(planned)
        assert self.scene.table().schema == ID_WITH_TWO_DECIMALS

    def test_adds_nothing_when_it_replans_immediately_after_the_apply(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert not replanned.changes_schema
        assert outcomes_of(replanned) == settled_outcomes_of(planned)

    def test_still_admits_every_file_when_only_the_last_two_are_selected(self) -> None:
        source = self.scene.from_files(self.second, self.third, self.fourth)

        plan = self.scene.plan(source)

        assert blocked_versions_of(plan) == []


class TestABlockedFileNeverNamesItselfAsTheFileItBreaks:
    def setup_method(self) -> None:
        self.scene, files = breaking_scene()
        [self.voided, self.breaker, self.widest] = files
        self.source = self.scene.from_files(*files)

    def test_blocks_only_the_file_whose_contribution_would_break_a_selected_file(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED, BLOCKED, MERGED]
        assert blocked_versions_of(plan) == [self.breaker]

    def test_names_the_column_and_the_selected_file_it_would_break(self) -> None:
        plan = self.scene.plan(self.source)

        reason = plan.files[1].reason
        assert reason is not None
        assert "z" in reason
        assert self.voided.key.uri in reason

    def test_does_not_name_the_blocked_file_itself(self) -> None:
        plan = self.scene.plan(self.source)

        reason = plan.files[1].reason
        assert reason is not None
        assert self.breaker.key.uri not in reason
        assert files_naming_themselves(plan) == []

    def test_does_not_name_the_blocked_file_itself_when_it_applies(self) -> None:
        result = self.scene.apply(self.source)

        assert files_naming_themselves(result.plan) == []
        assert blocked_versions_of(result.plan) == [self.breaker]

    def test_targets_the_type_of_the_files_that_merge(self) -> None:
        plan = self.scene.plan(self.source)

        assert plan.target == ID_ONLY.with_columns((Column.of("q", "decimal(10,4)"),))

    def test_reports_the_same_outcomes_when_it_applies(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == outcomes_of(planned)
        assert result.plan.target == planned.target

    def test_reports_the_same_reason_it_planned_when_it_applies(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert reasons_of(result.plan) == reasons_of(planned)


class TestAFileUnreadableUnderAnyTargetNamesItsColumnOnly:
    def setup_method(self) -> None:
        self.scene, files = conflicting_scene()
        [self.decimal, self.text] = files
        self.source = self.scene.from_files(*files)

    def test_blocks_the_file_whose_type_conflicts_with_the_final_target(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED, BLOCKED]

    def test_names_the_column_without_naming_any_file(self) -> None:
        plan = self.scene.plan(self.source)

        reason = plan.files[1].reason
        assert reason is not None
        assert "q" in reason
        assert self.text.key.uri not in reason
        assert self.decimal.key.uri not in reason

    def test_leaves_the_columns_of_the_blocked_file_out_of_the_target(self) -> None:
        plan = self.scene.plan(self.source)

        assert plan.target == ID_ONLY.with_columns((Column.of("q", "decimal(8,4)"),))


class TestAnImmediateReplanAfterAnApplyAgreesWithThePlan:
    @pytest.mark.parametrize("build", SCENES)
    def test_applies_the_outcomes_and_the_target_it_planned(
        self, build: Callable[[], tuple[RefreshScene, list[ObjectVersion]]]
    ) -> None:
        scene, files = build()
        source = scene.from_files(*files)
        planned = scene.plan(source)

        result = scene.apply(source)

        assert outcomes_of(result.plan) == outcomes_of(planned)
        assert result.plan.target == planned.target
        assert scene.table().schema == planned.target

    @pytest.mark.parametrize("build", SCENES)
    def test_changes_nothing_when_it_replans_after_the_apply(
        self, build: Callable[[], tuple[RefreshScene, list[ObjectVersion]]]
    ) -> None:
        scene, files = build()
        source = scene.from_files(*files)
        planned = scene.plan(source)
        scene.apply(source)

        replanned = scene.plan(source)

        assert not replanned.changes_schema
        assert outcomes_of(replanned) == settled_outcomes_of(planned)
        assert blocked_versions_of(replanned) == blocked_versions_of(planned)

    @pytest.mark.parametrize("build", SCENES)
    def test_keeps_the_reason_of_every_blocked_file_across_the_replan(
        self, build: Callable[[], tuple[RefreshScene, list[ObjectVersion]]]
    ) -> None:
        scene, files = build()
        source = scene.from_files(*files)
        planned = scene.plan(source)
        scene.apply(source)

        replanned = scene.plan(source)

        assert reasons_of(replanned) == [
            reason if file.outcome is BLOCKED else None
            for file, reason in zip(planned.files, reasons_of(planned), strict=True)
        ]

    @pytest.mark.parametrize("build", SCENES)
    def test_never_names_a_blocked_file_as_the_file_it_breaks(
        self, build: Callable[[], tuple[RefreshScene, list[ObjectVersion]]]
    ) -> None:
        scene, files = build()
        source = scene.from_files(*files)
        planned = scene.plan(source)
        applied = scene.apply(source)

        replanned = scene.plan(source)

        assert files_naming_themselves(planned) == []
        assert files_naming_themselves(applied.plan) == []
        assert files_naming_themselves(replanned) == []

    @pytest.mark.parametrize("build", SCENES)
    def test_repeats_the_same_apply_without_changing_the_table(
        self, build: Callable[[], tuple[RefreshScene, list[ObjectVersion]]]
    ) -> None:
        scene, files = build()
        source = scene.from_files(*files)
        first_run = scene.apply(source)

        repeated = scene.apply(source)

        assert repeated.decision is CommitDecision.UNCHANGED
        assert scene.table().schema == first_run.plan.target


class TestARivalLandsBetweenSelectionAndTheFirstCompareAndSwap:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.snapshot_version = self.scene.table().version_id
        self.rival_version: str | None = None
        self.sample = self.scene.put("sample.parquet", file_with(p=INT))
        self.source = self.scene.from_files(self.sample)
        self.scene.committer.before_refresh = self.add_the_notes_column

    def add_the_notes_column(self) -> None:
        self.scene.lake.catalog.update_schema(self.scene.table(), ID_WITH_NOTES)
        self.rival_version = self.scene.table().version_id

    def test_conflicts_on_the_snapshot_and_lands_on_the_retry(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.catalog.update_attempts == 2

    def test_keeps_the_rival_column_and_adds_the_refreshed_one(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.table().schema == ID_WITH_NOTES.with_columns(
            (Column.of("p", "int"),)
        )

    def test_supersedes_the_intent_of_the_attempt_that_conflicted(self) -> None:
        self.scene.apply(self.source)

        assert Counter(self.scene.change_statuses().values()) == {
            ChangeStatus.SUPERSEDED: 1,
            ChangeStatus.APPLIED: 1,
        }

    def test_bases_the_conflicted_intent_on_the_snapshot(self) -> None:
        self.scene.apply(self.source)

        [conflicted] = changes_with(self.scene, ChangeStatus.SUPERSEDED)
        assert conflicted.base_version_id == self.snapshot_version

    def test_bases_the_landed_change_on_the_table_the_rival_left(self) -> None:
        self.scene.apply(self.source)

        assert landed_change(self.scene).base_version_id == self.rival_version
        assert self.rival_version != self.snapshot_version

    def test_delivers_one_schema_change_for_the_attempt_that_landed(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.delivered_change_ids() == [landed_change(self.scene).id]

    def test_reports_nothing_new_when_it_replans_after_the_apply(self) -> None:
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert not replanned.changes_schema
        assert outcomes_of(replanned) == [UNCHANGED]


class TestTheRetryReselectsAgainstTheTableTheRivalLeft:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.first = self.scene.put("first.parquet", file_with(p=INT))
        self.second = self.scene.put("second.parquet", file_with(r=INT))
        self.source = self.scene.from_files(self.first, self.second)
        self.scene.committer.before_refresh = self.add_the_row_column

    def add_the_row_column(self) -> None:
        self.scene.lake.catalog.update_schema(self.scene.table(), ID_WITH_ROW)

    def test_plans_both_files_as_merging_before_the_rival_lands(self) -> None:
        self.scene.committer.before_refresh = lambda: None

        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED, MERGED]

    def test_reports_the_outcomes_of_the_retry(self) -> None:
        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [MERGED, UNCHANGED]
        assert result.plan.target == ID_WITH_ROW.with_columns((Column.of("p", "int"),))

    def test_lands_after_one_conflicting_compare_and_swap(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.catalog.update_attempts == 2
        assert self.scene.table().schema == ID_WITH_ROW.with_columns(
            (Column.of("p", "int"),)
        )


class TestARivalLandsAfterTheSnapshotWhenNothingNeedsWriting:
    def setup_method(self) -> None:
        self.scene = new_scene(ADDITIVE_STRICT_ON_MISSING)
        self.lacking = self.scene.put("lacking.parquet", file_with())
        self.source = self.scene.from_files(self.lacking)
        self.scene.committer.before_refresh = self.add_the_row_column

    def add_the_row_column(self) -> None:
        self.scene.lake.catalog.update_schema(self.scene.table(), ID_WITH_ROW)

    def test_judges_the_file_against_the_snapshot_it_checked(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.UNCHANGED
        assert outcomes_of(result.plan) == [UNCHANGED]

    def test_writes_and_delivers_nothing(self) -> None:
        self.scene.apply(self.source)

        assert self.scene.catalog.update_attempts == 0
        assert self.scene.sink.attempts == []
        assert self.scene.changes() == []

    def test_blocks_the_file_when_the_rival_lands_before_the_snapshot(self) -> None:
        merging = self.scene.put("merging.parquet", file_with(p=INT, r=INT))
        source = self.scene.from_files(self.lacking, merging)
        self.scene.committer.before_refresh = lambda: None
        self.scene.during_selection(self.add_the_row_column)

        result = self.scene.apply(source)

        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert result.decision is CommitDecision.EVOLVED


class ReadsAtFirstWrite(CountingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self.reads_at_first_write: int | None = None

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if self.reads_at_first_write is None:
            self.reads_at_first_write = self.reads
        super().update_schema(table, schema, change_id=change_id)


class TestTheFirstAttemptReadsTheCatalogNoMoreAfterTheSnapshot:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.catalog = ReadsAtFirstWrite(self.scene.lake.catalog)
        self.scene.use_catalog(self.catalog)
        self.sample = self.scene.put("sample.parquet", file_with(p=INT))
        self.reads_at_handover: int | None = None
        self.scene.committer.before_refresh = self.note_the_reads

    def note_the_reads(self) -> None:
        self.reads_at_handover = self.catalog.reads

    def test_writes_with_no_read_since_the_refresh_handed_over(self) -> None:
        result = self.scene.apply(self.scene.from_files(self.sample))

        assert result.decision is CommitDecision.EVOLVED
        assert self.reads_at_handover is not None
        assert self.catalog.reads_at_first_write == self.reads_at_handover

    def test_reads_again_only_after_the_first_write_conflicted(self) -> None:
        self.scene.use_catalog(RivalWinsCatalog(self.catalog, ID_WITH_NOTES))
        self.scene.committer.before_refresh = self.note_the_reads

        self.scene.apply(self.scene.from_files(self.sample))

        assert self.reads_at_handover is not None
        assert self.catalog.reads > self.reads_at_handover


class VanishesDuringTheFirstCas(VanishingCatalog):
    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self.vanish()
        raise CatalogConflict(table.ref)


class OwnershipTakenDuringTheFirstCas(OwnershipTakenCatalog):
    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self.take_over()
        raise CatalogConflict(table.ref)


class TestARetryRereadRunsTheChecksOfTheFreshRead:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.sample = self.scene.put("sample.parquet", file_with(p=INT))
        self.source = self.scene.from_files(self.sample)

    def test_refuses_when_the_table_vanished_during_the_first_compare_and_swap(
        self,
    ) -> None:
        self.scene.use_catalog(VanishesDuringTheFirstCas(self.scene.lake.catalog))

        with pytest.raises(RefreshError, match="does not exist in the catalog"):
            self.scene.apply(self.source)

    def test_refuses_when_ownership_was_lost_during_the_first_compare_and_swap(
        self,
    ) -> None:
        self.scene.use_catalog(OwnershipTakenDuringTheFirstCas(self.scene.lake.catalog))

        with pytest.raises(RefreshError, match="is not owned by"):
            self.scene.apply(self.source)

    def test_delivers_nothing_when_the_retry_refuses(self) -> None:
        self.scene.use_catalog(VanishesDuringTheFirstCas(self.scene.lake.catalog))

        with pytest.raises(RefreshError):
            self.scene.apply(self.source)

        assert self.scene.sink.attempts == []


class TestTheLandedRecordSamplesAFileOfTheAttemptThatLanded:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.blocked_later = self.scene.put(
            "blocked-later.parquet", file_with(p=INT, q=VOID)
        )
        self.selected = self.scene.put("selected.parquet", file_with(p=INT))
        self.source = self.scene.from_files(self.blocked_later, self.selected)

    def test_cites_the_file_selected_after_a_rival_won_the_first_compare_and_swap(
        self,
    ) -> None:
        self.scene.use_catalog(
            RivalWinsCatalog(self.scene.lake.catalog, ID_WITH_QUANTITY)
        )

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert landed_change(self.scene).sample_object.key == self.selected.key

    def test_cites_the_file_selected_after_a_rival_landed_before_the_first_write(
        self,
    ) -> None:
        self.scene.committer.before_refresh = lambda: (
            self.scene.lake.catalog.update_schema(self.scene.table(), ID_WITH_QUANTITY)
        )

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert landed_change(self.scene).sample_object.key == self.selected.key

    def test_keeps_the_sample_each_attempt_selected_on_its_own_intent(self) -> None:
        self.scene.use_catalog(
            RivalWinsCatalog(self.scene.lake.catalog, ID_WITH_QUANTITY)
        )

        self.scene.apply(self.source)

        [conflicted] = changes_with(self.scene, ChangeStatus.SUPERSEDED)
        assert conflicted.sample_object.key == self.blocked_later.key
        assert landed_change(self.scene).sample_object.key == self.selected.key

    def test_cites_the_first_file_when_no_rival_interferes(self) -> None:
        scene = new_scene()
        first = scene.put("first.parquet", file_with(p=INT, q=VOID))
        second = scene.put("second.parquet", file_with(r=INT))

        scene.apply(scene.from_files(first, second))

        assert landed_change(scene).sample_object.key == first.key


class TestTheRetryPrefersTheFirstFileThatMergesOverOneThatIsUnchanged:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.blocked_later = self.scene.put(
            "blocked-later.parquet", file_with(p=INT, q=VOID)
        )
        self.unchanged_later = self.scene.put(
            "unchanged-later.parquet", file_with(r=INT)
        )
        self.merging = self.scene.put("merging.parquet", file_with(s=INT, q=INT))
        self.source = self.scene.from_files(
            self.blocked_later, self.unchanged_later, self.merging
        )
        self.scene.use_catalog(
            RivalWinsCatalog(self.scene.lake.catalog, ID_WITH_QUANTITY_AND_ROW)
        )

    def test_plans_the_files_before_the_rival_wins(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [BLOCKED, MERGED, MERGED]

    def test_reports_the_outcomes_of_the_retry(self) -> None:
        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [BLOCKED, UNCHANGED, MERGED]
        assert self.scene.table().schema == ID_WITH_QUANTITY_AND_ROW.with_columns(
            (Column.of("s", "int"),)
        )

    def test_cites_the_first_merged_file_of_the_retry(self) -> None:
        self.scene.apply(self.source)

        assert landed_change(self.scene).sample_object.key == self.merging.key

    def test_cites_a_file_the_landed_plan_merges(self) -> None:
        result = self.scene.apply(self.source)

        merging_keys = [file.version.key for file in result.plan.files if file.merges]
        assert landed_change(self.scene).sample_object.key in merging_keys

    def test_delivers_one_schema_change_for_the_retry(self) -> None:
        self.scene.apply(self.source)

        assert len(self.scene.delivered(EventType.SCHEMA_CHANGED)) == 1
        assert self.scene.delivered_change_ids() == [landed_change(self.scene).id]


class TestTheStatusOfEveryRefreshRecordIsSettledAfterAConflictedApply:
    def test_leaves_no_record_applying_once_the_retry_is_confirmed(self) -> None:
        scene = new_scene()
        sample = scene.put("sample.parquet", file_with(p=INT))
        scene.use_catalog(RivalWinsCatalog(scene.lake.catalog, ID_WITH_NOTES))

        scene.apply(scene.from_files(sample))

        assert ChangeStatus.APPLYING not in scene.change_statuses().values()
        assert landed_change(scene).status is ChangeStatus.APPLIED
