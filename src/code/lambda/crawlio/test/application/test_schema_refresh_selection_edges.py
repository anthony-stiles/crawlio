import itertools
import random
from collections.abc import Sequence
from dataclasses import dataclass, replace

import pyarrow as pa
import pytest
from crawlio.application import refresh_selection, schema_refresh
from crawlio.application.refresh_selection import (
    FileEvidence,
    MergeSelector,
    SelectedFiles,
)
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshedFile,
    RefreshError,
    RefreshFileOutcome,
    RefreshFrom,
    RefreshLatest,
    RefreshPlan,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.hive_types import NULL_TYPE
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.reader_compatibility import UNKNOWN_READERS, Reader, ReaderSet
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import ADDITIVE, parquet_bytes, table_contract
from .refresh_fixtures import RefreshScene, approving_contract_of, outcomes_of
from .schema_committer_fixtures import RivalWinsCatalog

BLOCKED = RefreshFileOutcome.BLOCKED
MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED
UNREADABLE = RefreshFileOutcome.UNREADABLE

INT = pa.int32()
BIGINT = pa.int64()
VOID = pa.null()

ID_ONLY = Schema((Column.of("id", "bigint"),))
ID_WITH_QUANTITY = ID_ONLY.with_columns((Column.of("quantity", "int"),))
ID_WITH_WEIGHT = ID_ONLY.with_columns((Column.of("weight", "int"),))
ID_WITH_WEIGHT_AND_PRICE = ID_WITH_WEIGHT.with_columns((Column.of("price", "int"),))
ID_WITH_QUANTITY_AND_PRICE = ID_WITH_QUANTITY.with_columns((Column.of("price", "int"),))

COLUMN_NAMES = ("a", "b", "c")
BASE_STATES = ("absent", "int", "bigint")
VOID_AND_INT_STATES = ("absent", "void", "int")
ALL_STATES = ("absent", "void", "int", "bigint")
ATHENA_ONLY = ReaderSet((Reader.ATHENA_V3,))
STABILITY_SWEEP_SIZE = 60
REASON_SWEEP_SIZE = 150

type FileShape = dict[str, pa.DataType]


def policy_of(
    missing: EvolutionAction,
    narrower: EvolutionAction,
    readers: ReaderSet = UNKNOWN_READERS,
) -> EvolutionPolicy:
    return EvolutionPolicy.from_preset(
        EvolutionPreset.ADDITIVE,
        {
            ChangeKind.COLUMN_MISSING: missing,
            ChangeKind.TYPE_NARROWER_IN_FILE: narrower,
        },
        readers=readers,
    )


QUARANTINING_NARROWER = policy_of(EvolutionAction.IGNORE, EvolutionAction.QUARANTINE)
SWEEP_POLICIES = [
    pytest.param(
        policy_of(missing, narrower, readers),
        id=f"missing-{missing.value}-narrower-{narrower.value}-{label}",
    )
    for missing in (EvolutionAction.IGNORE, EvolutionAction.QUARANTINE)
    for narrower in (
        EvolutionAction.IGNORE,
        EvolutionAction.PROPOSE,
        EvolutionAction.QUARANTINE,
    )
    for label, readers in (("unknown", UNKNOWN_READERS), ("athena", ATHENA_ONLY))
]

VOID_THEN_WIDENED_FILES: tuple[FileShape, ...] = (
    {"a": VOID, "b": INT},
    {"b": BIGINT},
    {"a": BIGINT, "b": INT},
    {"a": BIGINT, "b": VOID},
)
DISPLACED_ANCHOR_FILES: tuple[FileShape, ...] = (
    {"a": VOID, "b": INT, "c": INT},
    {"b": BIGINT, "c": VOID},
    {"c": BIGINT},
    {"a": INT, "c": INT},
)
QUARANTINING_CHAINS = pytest.mark.parametrize(
    "shapes", [VOID_THEN_WIDENED_FILES, DISPLACED_ANCHOR_FILES], ids=["two", "three"]
)
NESTED_SHAPES = [
    pytest.param(
        pa.struct([("a", INT), ("b", VOID)]),
        pa.struct([("a", INT), ("b", INT)]),
        "attrs.b",
        id="struct",
    ),
    pytest.param(
        pa.map_(pa.string(), VOID), pa.map_(pa.string(), INT), "attrs.value", id="map"
    ),
    pytest.param(pa.list_(VOID), pa.list_(INT), "attrs.element", id="array"),
]


def file_with(**kinds: pa.DataType) -> bytes:
    fields = [pa.field("id", pa.int64())]
    columns: dict[str, list[int | None]] = {"id": [1, 2]}
    for name, kind in kinds.items():
        fields.append(pa.field(name, kind))
        columns[name] = [None, None]

    return parquet_bytes(columns, pa.schema(fields))


def scene_for(policy: EvolutionPolicy) -> RefreshScene:
    return RefreshScene(table_contract(evolution=policy), schema=ID_ONLY)


def settled(files: Sequence[RefreshedFile]) -> list[RefreshFileOutcome]:
    return [UNCHANGED if file.outcome is MERGED else file.outcome for file in files]


def blocked_versions_of(plan: RefreshPlan) -> list[ObjectVersion]:
    return [file.version for file in plan.files if file.outcome is BLOCKED]


def merged_versions_of(plan: RefreshPlan) -> list[ObjectVersion]:
    return [file.version for file in plan.files if file.outcome is MERGED]


def reasons_of(plan: RefreshPlan) -> list[str | None]:
    return [file.reason for file in plan.files]


def judgement_of(
    plan: RefreshPlan,
) -> tuple[list[RefreshFileOutcome], list[str | None], Schema]:
    return outcomes_of(plan), reasons_of(plan), plan.target


def put_shapes(scene: RefreshScene, shapes: Sequence[FileShape]) -> list[ObjectVersion]:
    return [
        scene.put(f"file-{index}.parquet", file_with(**shape))
        for index, shape in enumerate(shapes)
    ]


def schema_of(states: Sequence[str]) -> Schema:
    columns = [Column.of("id", "bigint")]
    for name, state in zip(COLUMN_NAMES, states, strict=True):
        if state == "void":
            columns.append(Column(name, NULL_TYPE))
        elif state != "absent":
            columns.append(Column.of(name, state))

    return Schema(tuple(columns))


@dataclass(frozen=True, slots=True)
class SweepCase:
    base: tuple[str, ...]
    files: tuple[tuple[str, ...], ...]


def sweep_cases(file_states: Sequence[str], seed: int, size: int) -> list[SweepCase]:
    generator = random.Random(seed)
    shapes = list(itertools.product(file_states, repeat=len(COLUMN_NAMES)))
    bases = list(itertools.product(BASE_STATES, repeat=len(COLUMN_NAMES)))

    return [
        SweepCase(
            generator.choice(bases),
            tuple(generator.choice(shapes) for _ in range(generator.randint(4, 6))),
        )
        for _ in range(size)
    ]


def selection_over(
    scene: RefreshScene,
    contract: TableContract,
    table_schema: Schema,
    files: Sequence[Sequence[str]],
) -> SelectedFiles:
    table = replace(scene.table(), schema=table_schema)
    evidences = tuple(
        FileEvidence(
            ObjectVersion(scene.key_of(f"file-{index}.parquet"), 1, f"etag-{index}"),
            schema_of(states),
        )
        for index, states in enumerate(files)
    )

    return MergeSelector(approving_contract_of(contract), table, evidences).select()


class TestAnImmediateReplanAfterAnApplyWithQuarantinedNarrowing:
    def planned_and_replanned(
        self, shapes: Sequence[FileShape]
    ) -> tuple[RefreshPlan, RefreshPlan]:
        scene = scene_for(QUARANTINING_NARROWER)
        source = scene.from_files(*put_shapes(scene, shapes))
        planned = scene.plan(source)
        scene.apply(source)

        return planned, scene.plan(source)

    @QUARANTINING_CHAINS
    def test_reports_the_same_outcomes_after_the_apply(
        self, shapes: tuple[FileShape, ...]
    ) -> None:
        planned, replanned = self.planned_and_replanned(shapes)

        assert outcomes_of(replanned) == settled(planned.files)
        assert not replanned.changes_schema

    @QUARANTINING_CHAINS
    def test_never_blocks_a_file_the_apply_merged(
        self, shapes: tuple[FileShape, ...]
    ) -> None:
        planned, replanned = self.planned_and_replanned(shapes)

        assert not set(merged_versions_of(planned)) & set(
            blocked_versions_of(replanned)
        )

    @QUARANTINING_CHAINS
    def test_changes_nothing_when_the_apply_is_repeated(
        self, shapes: tuple[FileShape, ...]
    ) -> None:
        scene = scene_for(QUARANTINING_NARROWER)
        source = scene.from_files(*put_shapes(scene, shapes))
        first = scene.apply(source)

        repeated = scene.apply(source)

        assert repeated.decision is CommitDecision.UNCHANGED
        assert scene.table().schema == first.plan.target


class TestAnImmediateReplanOverChainsOfVoidAndTypedFiles:
    @pytest.mark.parametrize("policy", SWEEP_POLICIES)
    def test_reports_the_same_outcomes_and_target_for_every_sampled_chain(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = scene_for(policy)
        unstable = []

        for case in sweep_cases(VOID_AND_INT_STATES, 11, STABILITY_SWEEP_SIZE):
            first = selection_over(
                scene, scene.contract, schema_of(case.base), case.files
            )
            second = selection_over(scene, scene.contract, first.target, case.files)
            if settled(first.files) != settled(second.files) or (
                first.target != second.target
            ):
                unstable.append(case)

        assert unstable == []


class TestABlockedReasonNamesOnlyAFileTheBlockedFileWouldBreak:
    @pytest.mark.parametrize("policy", SWEEP_POLICIES)
    def test_names_no_blocked_file_and_never_the_blocked_file_itself(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = scene_for(policy)
        misnamed = []
        reasonless = []

        for case in sweep_cases(ALL_STATES, 37, REASON_SWEEP_SIZE):
            selected = selection_over(
                scene, scene.contract, schema_of(case.base), case.files
            )
            for position, file in enumerate(selected.files):
                if file.outcome is not BLOCKED:
                    continue
                if not file.reason:
                    reasonless.append((case, position))
                for other, candidate in enumerate(selected.files):
                    named = f"would make {candidate.version.key.uri} unreadable"
                    if named in (file.reason or "") and (
                        other == position or not candidate.merges
                    ):
                        misnamed.append((case, position, other))

        assert reasonless == []
        assert misnamed == []


class TestLatestSelectsTheSameFilesAsTheFilesGivenExplicitly:
    def setup_method(self) -> None:
        self.scene = scene_for(ADDITIVE)
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT))
        self.fourth = self.scene.put("fourth.parquet", file_with(notes=INT))
        statuses = (
            ReceiptStatus.QUARANTINED,
            ReceiptStatus.COMMITTED,
            ReceiptStatus.QUARANTINED,
            ReceiptStatus.COMMITTED,
        )
        for version, status in zip(
            (self.first, self.second, self.third, self.fourth), statuses, strict=True
        ):
            self.scene.seed_receipt(version, status)

    def test_plans_all_four_receipts_like_the_files_in_the_order_they_completed(
        self,
    ) -> None:
        explicit = self.scene.plan(
            self.scene.from_files(self.first, self.second, self.third, self.fourth)
        )

        latest = self.scene.plan(RefreshLatest(4))

        assert outcomes_of(latest) == [MERGED, BLOCKED, MERGED, MERGED]
        assert judgement_of(latest) == judgement_of(explicit)

    def test_plans_only_the_newest_receipts_like_those_files_given_explicitly(
        self,
    ) -> None:
        explicit = self.scene.plan(
            self.scene.from_files(self.second, self.third, self.fourth)
        )

        latest = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(latest) == [BLOCKED, MERGED, MERGED]
        assert judgement_of(latest) == judgement_of(explicit)

    def test_applies_the_same_selection_the_explicit_files_apply(self) -> None:
        other = scene_for(ADDITIVE)
        versions = [
            other.put("first.parquet", file_with(weight=INT, quantity=VOID)),
            other.put("second.parquet", file_with(quantity=INT, price=VOID)),
            other.put("third.parquet", file_with(price=INT)),
            other.put("fourth.parquet", file_with(notes=INT)),
        ]
        explicit = other.apply(other.from_files(*versions))

        latest = self.scene.apply(RefreshLatest(4))

        assert outcomes_of(latest.plan) == outcomes_of(explicit.plan)
        assert self.scene.table().schema == other.table().schema


class TestUnreadableAndMissingFilesAmongTheSelection:
    def setup_method(self) -> None:
        self.scene = scene_for(ADDITIVE)
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT))
        self.corrupt = self.scene.put("corrupt.parquet", b"not a parquet file")
        self.missing = self.scene.key_of("missing.parquet")
        self.keys = (
            self.corrupt.key,
            self.first.key,
            self.missing,
            self.second.key,
            self.corrupt.key,
            self.third.key,
        )
        self.source = RefreshFrom(self.keys)

    def test_keeps_every_file_at_its_position_with_its_own_outcome(self) -> None:
        plan = self.scene.plan(self.source)

        assert [file.version.key for file in plan.files] == list(self.keys)
        assert outcomes_of(plan) == [
            UNREADABLE,
            MERGED,
            UNREADABLE,
            BLOCKED,
            UNREADABLE,
            MERGED,
        ]

    def test_names_the_column_that_blocks_the_second_file_and_no_unreadable_file(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        reason = reasons_of(plan)[3]
        assert reason is not None
        assert "price" in reason
        assert self.corrupt.key.uri not in reason
        assert self.missing.uri not in reason

    def test_commits_the_columns_of_the_merged_files_with_the_first_as_the_sample(
        self,
    ) -> None:
        result = self.scene.apply(self.source)

        [change] = self.scene.changes()
        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == ID_WITH_WEIGHT_AND_PRICE
        assert change.sample_object == self.first

    def test_reports_the_same_outcomes_when_it_replans_after_the_apply(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert outcomes_of(replanned) == settled(planned.files)
        assert not replanned.changes_schema

    def test_refuses_when_only_unreadable_and_blocked_files_remain(self) -> None:
        scene = RefreshScene(
            table_contract(evolution=ADDITIVE), schema=ID_WITH_QUANTITY
        )
        blocked = scene.put("blocked.parquet", file_with(weight=INT, quantity=VOID))
        corrupt = scene.put("corrupt.parquet", b"not a parquet file")
        source = RefreshFrom((corrupt.key, blocked.key, self.missing))

        with pytest.raises(RefreshError, match="no file can be merged"):
            scene.apply(source)

        assert scene.table().schema == ID_WITH_QUANTITY
        assert scene.sink.attempts == []


class ChainedFiles:
    def __init__(self, scene: RefreshScene) -> None:
        self.first = scene.put("first.parquet", file_with(weight=INT, quantity=VOID))
        self.second = scene.put("second.parquet", file_with(quantity=INT, price=VOID))
        self.third = scene.put("third.parquet", file_with(price=INT))
        self.rival = scene.put("rival.parquet", file_with(quantity=INT))
        self.source = scene.from_files(self.first, self.second, self.third)


class TestARivalWriteMovesTheSelectionWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = scene_for(ADDITIVE)
        self.files = ChainedFiles(self.scene)
        self.scene.during_selection(lambda: self.scene.ingest(self.files.rival))

    def refresh_change_samples(self) -> list[ObjectVersion | None]:
        return [change.sample_object for change in self.scene.changes()]

    def test_selects_the_files_against_the_table_the_rival_left(self) -> None:
        result = self.scene.apply(self.files.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [BLOCKED, BLOCKED, MERGED]
        assert self.scene.table().schema == ID_WITH_QUANTITY_AND_PRICE

    def test_names_the_columns_the_rival_made_unreadable(self) -> None:
        result = self.scene.apply(self.files.source)

        [first, second, third] = reasons_of(result.plan)
        assert first is not None
        assert "quantity" in first
        assert second is not None
        assert "price" in second
        assert third is None

    def test_cites_the_file_the_fresh_selection_merged_as_the_sample(self) -> None:
        self.scene.apply(self.files.source)

        samples = self.refresh_change_samples()
        assert self.files.third in samples
        assert self.files.first not in samples

    def test_approves_only_the_fingerprint_of_the_selected_file(self) -> None:
        result = self.scene.apply(self.files.source)

        assert self.scene.committer.approvals == [
            (
                self.scene.ref,
                frozenset({result.plan.files[2].observed_fingerprint}),
            )
        ]

    def test_delivers_the_schema_change_the_refresh_committed(self) -> None:
        self.scene.apply(self.files.source)

        [refreshed] = [
            change
            for change in self.scene.changes()
            if change.sample_object == self.files.third
        ]
        assert refreshed.id in self.scene.delivered_change_ids()

    def test_selects_the_same_files_for_the_latest_receipts(self) -> None:
        for version in (self.files.first, self.files.second, self.files.third):
            self.scene.seed_receipt(version, ReceiptStatus.COMMITTED)

        result = self.scene.apply(RefreshLatest(3))

        assert outcomes_of(result.plan) == [BLOCKED, BLOCKED, MERGED]
        assert self.scene.table().schema == ID_WITH_QUANTITY_AND_PRICE


class TestTheCompareAndSwapRefoldReselectsAgainstTheMovedTable:
    def setup_method(self) -> None:
        self.scene = scene_for(ADDITIVE)
        self.files = ChainedFiles(self.scene)

    def test_plans_the_first_file_as_merged_before_the_table_moves(self) -> None:
        plan = self.scene.plan(self.files.source)

        assert outcomes_of(plan) == [MERGED, BLOCKED, MERGED]

    def test_reselects_when_a_rival_ingests_before_the_commit(self) -> None:
        self.scene.committer.before_refresh = lambda: self.scene.ingest(
            self.files.rival
        )

        result = self.scene.apply(self.files.source)

        assert outcomes_of(result.plan) == [BLOCKED, BLOCKED, MERGED]
        assert result.plan.target == ID_WITH_QUANTITY_AND_PRICE
        assert self.scene.table().schema == result.plan.target

    def test_reselects_when_a_rival_wins_the_first_compare_and_swap(self) -> None:
        self.scene.use_catalog(
            RivalWinsCatalog(self.scene.lake.catalog, ID_WITH_QUANTITY)
        )

        result = self.scene.apply(self.files.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [BLOCKED, BLOCKED, MERGED]
        assert self.scene.table().schema == ID_WITH_QUANTITY_AND_PRICE

    def test_approves_only_the_fingerprint_of_the_file_the_refold_selected(
        self,
    ) -> None:
        self.scene.committer.before_refresh = lambda: self.scene.ingest(
            self.files.rival
        )

        result = self.scene.apply(self.files.source)

        assert self.scene.committer.approvals == [
            (
                self.scene.ref,
                frozenset({result.plan.files[2].observed_fingerprint}),
            )
        ]

    def test_reports_the_landed_outcomes_again_on_an_immediate_replan(self) -> None:
        self.scene.committer.before_refresh = lambda: self.scene.ingest(
            self.files.rival
        )
        result = self.scene.apply(self.files.source)

        replanned = self.scene.plan(self.files.source)

        assert outcomes_of(replanned) == settled(result.plan.files)
        assert not replanned.changes_schema


class TestTheCompareAndSwapRefoldLeavesNoFileToMerge:
    def setup_method(self) -> None:
        self.scene = scene_for(ADDITIVE)
        self.only = self.scene.put("only.parquet", file_with(weight=INT, quantity=VOID))
        self.rival = self.scene.put("rival.parquet", file_with(quantity=INT))
        self.source = self.scene.from_files(self.only)
        self.scene.committer.before_refresh = lambda: self.scene.ingest(self.rival)

    def test_quarantines_the_refresh_when_the_rival_blocks_the_only_planned_file(
        self,
    ) -> None:
        assert outcomes_of(self.scene.plan(self.source)) == [MERGED]

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.QUARANTINED
        assert not result.readmits
        assert outcomes_of(result.plan) == [BLOCKED]
        assert "quantity" in str(result.plan.files[0].reason)

    def test_leaves_the_table_the_rival_wrote_and_approves_nothing(self) -> None:
        result = self.scene.apply(self.source)

        assert self.scene.table().schema == ID_WITH_QUANTITY
        assert result.approved == ()
        assert self.scene.committer.approvals == []

    def test_delivers_one_quarantine_for_the_blocked_file(self) -> None:
        self.scene.apply(self.source)

        [quarantined] = self.scene.delivered(EventType.SCHEMA_QUARANTINED)
        assert self.only.key.uri in str(quarantined.detail)


class TestFilesAreProjectedWhenTheyAreRead:
    def test_drops_a_partition_column_from_the_fingerprint_and_the_target(
        self,
    ) -> None:
        scene = scene_for(ADDITIVE)
        plain = scene.put("plain.parquet", file_with(weight=INT))
        partitioned = scene.put(
            "partitioned.parquet",
            file_with(weight=INT, arrivalyear=pa.string(), arrivalhour=INT),
        )

        plan = scene.plan(scene.from_files(plain, partitioned))

        [first, second] = plan.files
        assert plan.target == ID_WITH_WEIGHT
        assert second.observed_fingerprint == first.observed_fingerprint
        assert first.observed_fingerprint == ID_WITH_WEIGHT.fingerprint()

    def test_never_blocks_files_that_differ_only_in_a_partition_column_type(
        self,
    ) -> None:
        scene = scene_for(ADDITIVE)
        textual = scene.put(
            "textual.parquet", file_with(weight=INT, arrivalyear=pa.string())
        )
        numeric = scene.put("numeric.parquet", file_with(weight=INT, arrivalyear=INT))

        plan = scene.plan(scene.from_files(textual, numeric))

        assert outcomes_of(plan) == [MERGED, UNCHANGED]

    @pytest.mark.parametrize(("void_type", "typed_type", "path"), NESTED_SHAPES)
    def test_blocks_a_nested_void_file_whichever_order_the_typed_file_comes_in(
        self, void_type: pa.DataType, typed_type: pa.DataType, path: str
    ) -> None:
        scene = scene_for(ADDITIVE)
        void = scene.put("void.parquet", file_with(attrs=void_type))
        typed = scene.put("typed.parquet", file_with(attrs=typed_type))

        before = scene.plan(scene.from_files(void, typed))
        after = scene.plan(scene.from_files(typed, void))

        assert outcomes_of(before) == [BLOCKED, MERGED]
        assert outcomes_of(after) == [MERGED, BLOCKED]
        assert path in str(before.files[0].reason)
        assert before.target == after.target

    @pytest.mark.parametrize(("void_type", "typed_type", "path"), NESTED_SHAPES)
    def test_reports_the_same_nested_outcomes_after_the_apply(
        self, void_type: pa.DataType, typed_type: pa.DataType, path: str
    ) -> None:
        scene = scene_for(ADDITIVE)
        void = scene.put("void.parquet", file_with(attrs=void_type))
        typed = scene.put("typed.parquet", file_with(attrs=typed_type))
        source = scene.from_files(void, typed)
        scene.apply(source)

        replanned = scene.plan(source)

        assert outcomes_of(replanned) == [BLOCKED, UNCHANGED]
        assert path in str(replanned.files[0].reason)


class TestRepeatedFilesInOneSelection:
    def test_merges_a_repeated_file_once_and_reports_the_copy_unchanged(self) -> None:
        scene = scene_for(ADDITIVE)
        weight = scene.put("weight.parquet", file_with(weight=INT))
        source = scene.from_files(weight, weight)

        result = scene.apply(source)

        assert outcomes_of(result.plan) == [MERGED, UNCHANGED]
        assert len(scene.changes()) == 1
        assert outcomes_of(scene.plan(source)) == [UNCHANGED, UNCHANGED]

    def test_blocks_every_copy_of_a_void_file_for_the_same_reason(self) -> None:
        scene = scene_for(ADDITIVE)
        void = scene.put("void.parquet", file_with(weight=VOID))
        typed = scene.put("typed.parquet", file_with(weight=INT))

        plan = scene.plan(scene.from_files(void, void, typed))

        assert outcomes_of(plan) == [BLOCKED, BLOCKED, MERGED]
        assert reasons_of(plan)[0] == reasons_of(plan)[1]
        assert plan.target == ID_WITH_WEIGHT


class TestTheExportsMovedToTheSelectionModule:
    def test_describes_a_merged_file_by_the_effective_action_of_each_change(
        self,
    ) -> None:
        scene = scene_for(ADDITIVE)
        files = ChainedFiles(scene)

        plan = scene.plan(files.source)

        assert plan.files[0].lines() == (
            f"{files.first.key.uri}: merged",
            "  apply: column_added weight (- -> int)",
        )
        assert plan.files[2].lines() == (
            f"{files.third.key.uri}: merged",
            "  apply: column_added price (- -> int)",
            "  ignore: column_missing weight (int -> -)",
        )

    def test_describes_a_blocked_file_by_its_reason_alone(self) -> None:
        scene = scene_for(ADDITIVE)
        files = ChainedFiles(scene)

        plan = scene.plan(files.source)

        assert plan.files[1].lines() == (
            f"{files.second.key.uri}: blocked",
            "  reason: type_narrower_in_file price (int -> void)",
        )
        assert plan.lines()[-1] == "target: id bigint, weight int, price int"

    def test_approves_only_merging_files_whose_changes_are_not_proposals(
        self,
    ) -> None:
        scene = scene_for(ADDITIVE)
        scene.ingest(scene.put("narrow.parquet", file_with(weight=INT)))
        widened = scene.put("widened.parquet", file_with(weight=BIGINT))
        typed = scene.put("typed.parquet", file_with(quantity=INT))
        void = scene.put("void.parquet", file_with(quantity=VOID))

        plan = scene.plan(scene.from_files(widened, typed, void))

        assert outcomes_of(plan) == [UNCHANGED, MERGED, BLOCKED]
        assert [file.approves for file in plan.files] == [False, True, False]

    def test_exposes_the_same_classes_from_both_modules(self) -> None:
        assert schema_refresh.RefreshedFile is refresh_selection.RefreshedFile
        assert schema_refresh.RefreshFileOutcome is refresh_selection.RefreshFileOutcome

    def test_keeps_both_names_in_the_refresh_module_exports(self) -> None:
        assert "RefreshedFile" in schema_refresh.__all__
        assert "RefreshFileOutcome" in schema_refresh.__all__

    def test_keeps_the_outcome_values_operators_see(self) -> None:
        assert [outcome.value for outcome in RefreshFileOutcome] == [
            "merged",
            "unchanged",
            "blocked",
            "unreadable",
        ]
