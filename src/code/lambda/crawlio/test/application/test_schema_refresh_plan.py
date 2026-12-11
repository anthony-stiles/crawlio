from collections.abc import Callable
from dataclasses import dataclass

import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshedFile,
    RefreshError,
    RefreshFileOutcome,
    RefreshFrom,
    RefreshLatest,
    RefreshPlan,
    RefreshResult,
    RefreshSource,
    SchemaRefresh,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.events import RejectionReason
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    BUCKET,
    DATABASE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    REGION_LAYOUT,
    STRICT,
    Lake,
    resolved_changes,
    table_contract,
)
from .ingest_fixtures import NOT_PARQUET, QUANTITY_FILE, untouched_version
from .refresh_fixtures import (
    CSV_QUANTITY_FILE,
    CSV_RENAMED_FILE,
    FOREIGN_OWNER,
    ID_ONLY_FILE,
    ID_WIDENED,
    INT_ID_SCHEMA,
    INT_ID_WITH_QUANTITY,
    INVENTORY_FILE,
    INVENTORY_WITH_JSON_QUANTITY,
    INVENTORY_WITH_PRICE,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    INVENTORY_WITH_QUANTITY_TEXT,
    INVENTORY_WITH_WEIGHT,
    JSON_NULLS_ONLY_FILE,
    JSON_QUANTITY_FILE,
    JSON_TEXT_ID_FILE,
    MANUAL_FOR_ATHENA,
    MANUAL_STRICT_ON_MISSING,
    NAME_MISSING,
    PRICE_FILE,
    QUANTITY_ADDED,
    REGION_ONLY_FILE,
    TEXT_ID_FILE,
    TEXT_ID_QUANTITY_FILE,
    TEXT_WEIGHT_FILE,
    WEIGHT_FILE,
    RefreshScene,
    approving_contract_of,
    csv_contract,
    json_contract,
    keys_of,
    outcomes_of,
    sha256_contract,
)

AUTO = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED
BLOCKED = RefreshFileOutcome.BLOCKED
UNREADABLE = RefreshFileOutcome.UNREADABLE

TEXT_ID_CONFLICT = SchemaChange(
    ChangeKind.TYPE_CONFLICT, "id", PrimitiveType("bigint"), PrimitiveType("string")
)
TEXT_WEIGHT_CONFLICT = SchemaChange(
    ChangeKind.TYPE_CONFLICT,
    "weight",
    PrimitiveType("double"),
    PrimitiveType("string"),
)
UNKNOWN_TABLE = TableRef(DATABASE, "customers")
SAMPLE_VERSION = untouched_version(ObjectKey(BUCKET, "lake/inventory/part-0.parquet"))
APPLIED_QUANTITY = ResolvedChange(
    QUANTITY_ADDED, EvolutionAction.APPLY, EvolutionAction.APPLY
)
PROPOSED_QUANTITY = ResolvedChange(
    QUANTITY_ADDED, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
)
UNSAFE_WIDENING = ResolvedChange(
    ID_WIDENED,
    EvolutionAction.APPLY,
    EvolutionAction.PROPOSE,
    "readerUnsafe:parquet:int->bigint",
)
IGNORED_MISSING = ResolvedChange(
    NAME_MISSING, EvolutionAction.IGNORE, EvolutionAction.IGNORE
)
BLOCKING_CONFLICT = ResolvedChange(
    TEXT_ID_CONFLICT, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
)


def run_plan(refresh: SchemaRefresh, table: TableRef, source: RefreshSource) -> object:
    return refresh.plan(table, source)


def run_apply(refresh: SchemaRefresh, table: TableRef, source: RefreshSource) -> object:
    return refresh.apply(table, source, "refresh-1")


OPERATIONS = [
    pytest.param(run_plan, id="plan"),
    pytest.param(run_apply, id="apply"),
]


def file_of(outcome: RefreshFileOutcome, *changes: ResolvedChange) -> RefreshedFile:
    return RefreshedFile(
        SAMPLE_VERSION, outcome, observed_fingerprint="fingerprint", changes=changes
    )


def applied_changes_of(file: RefreshedFile) -> tuple[SchemaChange, ...]:
    return tuple(
        resolved.change
        for resolved in file.changes
        if resolved.effective is EvolutionAction.APPLY
    )


def blocking_changes_of(file: RefreshedFile) -> tuple[SchemaChange, ...]:
    return tuple(resolved.change for resolved in file.changes)


class TestRefreshSelections:
    def test_from_refuses_an_empty_list_of_keys(self) -> None:
        with pytest.raises(RefreshError):
            RefreshFrom(())

    @pytest.mark.parametrize("count", [0, -1])
    def test_latest_refuses_a_count_below_one(self, count: int) -> None:
        with pytest.raises(RefreshError):
            RefreshLatest(count)


class TestRefreshedFileVerdicts:
    @pytest.mark.parametrize(
        ("outcome", "merges"),
        [
            (MERGED, True),
            (UNCHANGED, True),
            (BLOCKED, False),
            (UNREADABLE, False),
        ],
    )
    def test_merges_only_when_merged_or_unchanged(
        self, outcome: RefreshFileOutcome, merges: bool
    ) -> None:
        assert file_of(outcome).merges is merges

    @pytest.mark.parametrize(
        ("outcome", "changes", "approves"),
        [
            pytest.param(MERGED, (), True, id="merged-without-changes"),
            pytest.param(MERGED, (APPLIED_QUANTITY,), True, id="merged-applied"),
            pytest.param(
                MERGED,
                (APPLIED_QUANTITY, IGNORED_MISSING),
                True,
                id="merged-with-ignored",
            ),
            pytest.param(
                MERGED,
                (UNSAFE_WIDENING, APPLIED_QUANTITY),
                False,
                id="merged-with-unsafe-widening",
            ),
            pytest.param(UNCHANGED, (), True, id="unchanged"),
            pytest.param(
                UNCHANGED, (PROPOSED_QUANTITY,), False, id="unchanged-proposed"
            ),
            pytest.param(BLOCKED, (BLOCKING_CONFLICT,), False, id="blocked"),
            pytest.param(UNREADABLE, (), False, id="unreadable"),
        ],
    )
    def test_approves_only_a_merging_file_with_nothing_left_proposed(
        self,
        outcome: RefreshFileOutcome,
        changes: tuple[ResolvedChange, ...],
        approves: bool,
    ) -> None:
        assert file_of(outcome, *changes).approves is approves


class TestRefreshPlanVerdicts:
    def setup_method(self) -> None:
        self.table = Lake.create().create_table(
            table_contract(evolution=MANUAL), INVENTORY_SCHEMA
        )

    def test_changes_the_schema_when_the_target_differs_from_the_table(self) -> None:
        plan = RefreshPlan(self.table, (), INVENTORY_WITH_QUANTITY)

        assert plan.changes_schema is True

    def test_keeps_the_schema_when_the_target_equals_the_table_schema(self) -> None:
        plan = RefreshPlan(self.table, (), INVENTORY_SCHEMA)

        assert plan.changes_schema is False

    @pytest.mark.parametrize("decision", list(CommitDecision))
    def test_result_readmits_only_after_an_evolved_or_unchanged_table(
        self, decision: CommitDecision
    ) -> None:
        plan = RefreshPlan(self.table, (), INVENTORY_SCHEMA)

        result = RefreshResult(plan, decision, ())

        assert result.readmits is (
            decision in (CommitDecision.EVOLVED, CommitDecision.UNCHANGED)
        )


@dataclass(frozen=True, slots=True)
class FormatCase:
    contract: TableContract
    extended_file: bytes
    expected: Schema


FORMAT_CASES = [
    pytest.param(
        FormatCase(
            table_contract(evolution=MANUAL), QUANTITY_FILE, INVENTORY_WITH_QUANTITY
        ),
        id="parquet",
    ),
    pytest.param(
        FormatCase(
            json_contract(MANUAL), JSON_QUANTITY_FILE, INVENTORY_WITH_JSON_QUANTITY
        ),
        id="json",
    ),
    pytest.param(
        FormatCase(
            csv_contract(MANUAL), CSV_QUANTITY_FILE, INVENTORY_WITH_QUANTITY_TEXT
        ),
        id="csv",
    ),
]


class TestPlanReadsEvidence:
    @pytest.mark.parametrize("case", FORMAT_CASES)
    def test_merges_the_column_a_file_adds_for_every_file_format(
        self, case: FormatCase
    ) -> None:
        scene = RefreshScene(case.contract)
        version = scene.put("part-0", case.extended_file)
        added = case.expected.columns[-1]

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is MERGED
        assert file.observed_fingerprint == case.expected.fingerprint()
        assert applied_changes_of(file) == (
            SchemaChange(ChangeKind.COLUMN_ADDED, added.name, None, added.type),
        )
        assert plan.target == case.expected
        assert plan.changes_schema is True
        assert plan.table == scene.table()

    @pytest.mark.parametrize(
        "policy",
        [
            pytest.param(MANUAL, id="manual"),
            pytest.param(ADDITIVE, id="additive"),
            pytest.param(STRICT, id="strict"),
            pytest.param(AUTO, id="auto"),
        ],
    )
    def test_merges_a_new_column_whatever_the_contract_preset(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = RefreshScene(table_contract(evolution=policy))
        version = scene.put("quantity.parquet", QUANTITY_FILE)

        plan = scene.plan(scene.from_files(version))

        assert outcomes_of(plan) == [MERGED]
        assert plan.target == INVENTORY_WITH_QUANTITY

    def test_changes_nothing_when_only_planning(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        before = scene.table()
        version = scene.put("quantity.parquet", QUANTITY_FILE)

        scene.plan(scene.from_files(version))

        assert scene.table() == before
        assert scene.changes() == []
        assert scene.sink.attempts == []
        assert scene.committer.refresh_calls == []


class TestPlanFoldsFilesInOrder:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=MANUAL))

    @pytest.mark.parametrize(
        ("order", "expected"),
        [
            pytest.param(
                ("price", "quantity"),
                INVENTORY_SCHEMA.with_columns(
                    (Column.of("price", "double"), Column.of("quantity", "int"))
                ),
                id="price-first",
            ),
            pytest.param(
                ("quantity", "price"),
                INVENTORY_WITH_QUANTITY_AND_PRICE,
                id="quantity-first",
            ),
        ],
    )
    def test_appends_columns_in_the_order_the_files_are_given(
        self, order: tuple[str, str], expected: Schema
    ) -> None:
        files = {
            "price": self.scene.put("price.parquet", PRICE_FILE),
            "quantity": self.scene.put("quantity.parquet", QUANTITY_FILE),
        }
        given = [files[name] for name in order]

        plan = self.scene.plan(self.scene.from_files(*given))

        assert keys_of(plan) == [version.key for version in given]
        assert outcomes_of(plan) == [MERGED, MERGED]
        assert plan.target == expected

    def test_reports_a_file_unchanged_once_an_earlier_file_merged_its_column(
        self,
    ) -> None:
        first = self.scene.put("quantity-1.parquet", QUANTITY_FILE)
        second = self.scene.put("quantity-2.parquet", QUANTITY_FILE)

        plan = self.scene.plan(self.scene.from_files(first, second))

        assert outcomes_of(plan) == [MERGED, UNCHANGED]
        assert all(file.approves for file in plan.files)
        assert plan.target == INVENTORY_WITH_QUANTITY

    def test_judges_each_file_against_the_schema_merged_so_far(self) -> None:
        weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        text_weight = self.scene.put("text-weight.parquet", TEXT_WEIGHT_FILE)

        plan = self.scene.plan(self.scene.from_files(weight, text_weight))

        assert outcomes_of(plan) == [MERGED, BLOCKED]
        assert blocking_changes_of(plan.files[1]) == (TEXT_WEIGHT_CONFLICT,)
        assert plan.target == INVENTORY_WITH_WEIGHT

    def test_a_blocked_file_adds_nothing_to_the_target(self) -> None:
        blocked = self.scene.put("conflict.parquet", TEXT_ID_QUANTITY_FILE)
        merged = self.scene.put("price.parquet", PRICE_FILE)
        evidence = Schema(
            (
                Column.of("id", "string"),
                Column.of("name", "string"),
                Column.of("quantity", "int"),
            )
        )

        plan = self.scene.plan(self.scene.from_files(blocked, merged))

        assert outcomes_of(plan) == [BLOCKED, MERGED]
        assert plan.files[0].observed_fingerprint == evidence.fingerprint()
        assert plan.target == INVENTORY_WITH_PRICE


@dataclass(frozen=True, slots=True)
class ConflictCase:
    contract: TableContract
    file: bytes
    kind: ChangeKind


CONFLICT_CASES = [
    pytest.param(
        ConflictCase(
            table_contract(evolution=MANUAL), TEXT_ID_FILE, ChangeKind.TYPE_CONFLICT
        ),
        id="parquet-type-conflict",
    ),
    pytest.param(
        ConflictCase(
            json_contract(MANUAL), JSON_TEXT_ID_FILE, ChangeKind.TYPE_CONFLICT
        ),
        id="json-type-conflict",
    ),
    pytest.param(
        ConflictCase(
            csv_contract(MANUAL), CSV_RENAMED_FILE, ChangeKind.POSITION_MISMATCH
        ),
        id="csv-position-mismatch",
    ),
]


class TestPlanBlocksConflicts:
    @pytest.mark.parametrize("case", CONFLICT_CASES)
    def test_blocks_a_file_whose_columns_conflict_with_the_table(
        self, case: ConflictCase
    ) -> None:
        scene = RefreshScene(case.contract)
        version = scene.put("conflict", case.file)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is BLOCKED
        assert {resolved.change.kind for resolved in file.changes} == {case.kind}
        assert {resolved.effective for resolved in file.changes} == {
            EvolutionAction.QUARANTINE
        }
        assert file.merges is False
        assert file.approves is False
        assert plan.target == INVENTORY_SCHEMA
        assert plan.changes_schema is False

    def test_names_the_blocking_changes_in_the_reason(self) -> None:
        contract = table_contract(evolution=MANUAL)
        scene = RefreshScene(contract)
        version = scene.put("conflict.parquet", TEXT_ID_QUANTITY_FILE)

        [file] = scene.plan(scene.from_files(version)).files

        assert file.changes == resolved_changes(
            approving_contract_of(contract), [TEXT_ID_CONFLICT]
        )
        assert file.reason is not None
        assert TEXT_ID_CONFLICT.describe() in file.reason


class TestPlanWidensOnlyWhatReadersCanRead:
    def test_leaves_a_reader_unsafe_widening_proposed(self) -> None:
        contract = table_contract(evolution=MANUAL)
        scene = RefreshScene(contract, schema=INT_ID_SCHEMA)
        version = scene.put("wide.parquet", INVENTORY_FILE)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is UNCHANGED
        assert file.changes == resolved_changes(
            approving_contract_of(contract), [ID_WIDENED]
        )
        assert file.merges is True
        assert file.approves is False
        assert plan.target == INT_ID_SCHEMA
        assert plan.changes_schema is False

    def test_merges_a_new_column_but_keeps_the_unsafe_widening_proposed(self) -> None:
        contract = table_contract(evolution=MANUAL)
        scene = RefreshScene(contract, schema=INT_ID_SCHEMA)
        version = scene.put("wide-quantity.parquet", QUANTITY_FILE)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is MERGED
        assert file.changes == resolved_changes(
            approving_contract_of(contract), [ID_WIDENED, QUANTITY_ADDED]
        )
        assert file.approves is False
        assert plan.target == INT_ID_WITH_QUANTITY

    def test_applies_a_widening_the_configured_readers_can_read(self) -> None:
        scene = RefreshScene(
            table_contract(evolution=MANUAL_FOR_ATHENA), schema=INT_ID_SCHEMA
        )
        version = scene.put("wide.parquet", INVENTORY_FILE)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is MERGED
        assert file.approves is True
        assert plan.target == INVENTORY_SCHEMA


@dataclass(frozen=True, slots=True)
class EmptyEvidenceCase:
    contract: TableContract
    file: bytes
    values: tuple[str, ...]


EMPTY_EVIDENCE_CASES = [
    pytest.param(
        EmptyEvidenceCase(
            table_contract(layout=REGION_LAYOUT, evolution=MANUAL_STRICT_ON_MISSING),
            REGION_ONLY_FILE,
            ("eu",),
        ),
        id="parquet-only-a-partition-column",
    ),
    pytest.param(
        EmptyEvidenceCase(
            json_contract(MANUAL_STRICT_ON_MISSING),
            JSON_NULLS_ONLY_FILE,
            ("2026", "10", "28", "15"),
        ),
        id="json-only-nulls",
    ),
]


class TestPlanEmptyEvidence:
    @pytest.mark.parametrize("case", EMPTY_EVIDENCE_CASES)
    def test_reports_a_file_without_typed_columns_unchanged(
        self, case: EmptyEvidenceCase
    ) -> None:
        scene = RefreshScene(case.contract)
        version = scene.put("empty", case.file, case.values)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is UNCHANGED
        assert file.observed_fingerprint == Schema(()).fingerprint()
        assert file.changes == ()
        assert file.approves is True
        assert plan.target == INVENTORY_SCHEMA
        assert plan.changes_schema is False

    def test_blocks_a_typed_file_missing_a_column_under_the_same_policy(self) -> None:
        contract = table_contract(
            layout=REGION_LAYOUT, evolution=MANUAL_STRICT_ON_MISSING
        )
        scene = RefreshScene(contract)
        version = scene.put("id-only.parquet", ID_ONLY_FILE, ("eu",))

        [file] = scene.plan(scene.from_files(version)).files

        assert file.outcome is BLOCKED
        assert file.changes == resolved_changes(
            approving_contract_of(contract), [NAME_MISSING]
        )


class TestPlanFromKeys:
    def setup_method(self) -> None:
        self.contract = table_contract(evolution=MANUAL, exclude=("staging/**",))
        self.scene = RefreshScene(
            self.contract, others=[table_contract("rates", evolution=MANUAL)]
        )

    def test_reports_a_key_missing_from_the_store_as_unreadable(self) -> None:
        missing = self.scene.key_of("gone.parquet")
        present = self.scene.put("quantity.parquet", QUANTITY_FILE)

        plan = self.scene.plan(RefreshFrom((missing, present.key)))

        gone, found = plan.files
        assert gone.version.key == missing
        assert gone.outcome is UNREADABLE
        assert gone.observed_fingerprint is None
        assert gone.reason is not None
        assert missing.uri in gone.reason
        assert gone.merges is False
        assert found.outcome is MERGED
        assert plan.target == INVENTORY_WITH_QUANTITY

    def test_reports_bytes_that_are_not_parquet_as_unreadable(self) -> None:
        junk = self.scene.put("junk.parquet", NOT_PARQUET)
        present = self.scene.put("price.parquet", PRICE_FILE)

        plan = self.scene.plan(self.scene.from_files(junk, present))

        assert outcomes_of(plan) == [UNREADABLE, MERGED]
        assert plan.files[0].observed_fingerprint is None
        assert plan.files[0].reason
        assert plan.target == INVENTORY_WITH_PRICE

    @pytest.mark.parametrize("operation", OPERATIONS)
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            pytest.param(
                ObjectKey(BUCKET, "lake/reports/part-0.parquet"),
                "untracked",
                id="untracked",
            ),
            pytest.param(
                ObjectKey("example-other", "lake/inventory/part-0.parquet"),
                "untracked",
                id="other-bucket",
            ),
            pytest.param(
                ObjectKey(BUCKET, "lake/inventory/staging/part-0.parquet"),
                "excluded",
                id="excluded",
            ),
            pytest.param(
                ObjectKey(BUCKET, "lake/inventory/_SUCCESS"), "hidden", id="hidden"
            ),
            pytest.param(
                ObjectKey(BUCKET, "lake/inventory/stray.parquet"),
                "layout_violation",
                id="misplaced",
            ),
            pytest.param(
                ObjectKey(
                    BUCKET,
                    "lake/rates/arrivalYear=2026/arrivalMonth=10/"
                    "arrivalDay=28/arrivalHour=15/part-0.parquet",
                ),
                "rates",
                id="another-table",
            ),
        ],
    )
    def test_refuses_a_key_that_does_not_belong_to_the_table(
        self,
        operation: Callable[[SchemaRefresh, TableRef, RefreshSource], object],
        key: ObjectKey,
        expected: str,
    ) -> None:
        with pytest.raises(RefreshError) as refusal:
            operation(self.scene.refresh, self.scene.ref, RefreshFrom((key,)))

        assert key.uri in str(refusal.value)
        assert expected in str(refusal.value)

    def test_refuses_the_whole_selection_when_one_key_belongs_elsewhere(self) -> None:
        valid = self.scene.put("quantity.parquet", QUANTITY_FILE)
        elsewhere = ObjectKey(BUCKET, "lake/reports/part-0.parquet")
        before = self.scene.table()

        with pytest.raises(RefreshError):
            self.scene.apply(RefreshFrom((valid.key, elsewhere)))

        assert self.scene.table() == before
        assert self.scene.committer.refresh_calls == []
        assert self.scene.sink.attempts == []


class TestPlanLatest:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=STRICT))
        self.versions = {
            "q1": self.scene.put("q1.parquet", QUANTITY_FILE),
            "c1": self.scene.put("c1.parquet", INVENTORY_FILE),
            "q2": self.scene.put("q2.parquet", PRICE_FILE),
            "c2": self.scene.put("c2.parquet", INVENTORY_FILE),
        }
        self.seed("q1", ReceiptStatus.QUARANTINED)
        self.seed("c1", ReceiptStatus.COMMITTED)
        self.seed("q2", ReceiptStatus.QUARANTINED)
        self.seed("c2", ReceiptStatus.COMMITTED)

    def seed(self, name: str, status: ReceiptStatus) -> None:
        self.scene.seed_receipt(self.versions[name], status)

    @pytest.mark.parametrize(
        ("count", "expected_files"),
        [
            pytest.param(1, ["c2"], id="newest-only"),
            pytest.param(2, ["q2", "c2"], id="newest-of-both-statuses"),
            pytest.param(3, ["c1", "q2", "c2"], id="oldest-first-fold"),
            pytest.param(4, ["q1", "c1", "q2", "c2"], id="all-receipts"),
            pytest.param(10, ["q1", "c1", "q2", "c2"], id="more-than-exist"),
        ],
    )
    def test_folds_the_newest_committed_and_quarantined_files_oldest_first(
        self, count: int, expected_files: list[str]
    ) -> None:
        plan = self.scene.plan(RefreshLatest(count))

        assert keys_of(plan) == [self.versions[name].key for name in expected_files]

    def test_appends_columns_in_arrival_order(self) -> None:
        plan = self.scene.plan(RefreshLatest(4))

        assert outcomes_of(plan) == [MERGED, UNCHANGED, MERGED, UNCHANGED]
        assert plan.target == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_leaves_out_columns_only_older_files_carry(self) -> None:
        plan = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(plan) == [UNCHANGED, MERGED, UNCHANGED]
        assert plan.target == INVENTORY_WITH_PRICE

    def test_ignores_receipts_of_other_statuses_and_other_tables(self) -> None:
        for status in (
            ReceiptStatus.REJECTED,
            ReceiptStatus.IGNORED,
            ReceiptStatus.SUPERSEDED,
            ReceiptStatus.REMOVED,
        ):
            version = self.scene.put(f"{status.value}.parquet", WEIGHT_FILE)
            self.scene.seed_receipt(version, status)
        rates = self.scene.put("rates.parquet", WEIGHT_FILE, ("2026", "10", "28", "16"))
        self.scene.seed_receipt(
            rates, ReceiptStatus.COMMITTED, TableRef(DATABASE, "rates")
        )

        plan = self.scene.plan(RefreshLatest(10))

        assert keys_of(plan) == [
            self.versions[name].key for name in ["q1", "c1", "q2", "c2"]
        ]

    def test_reports_a_file_removed_since_its_receipt_as_unreadable(self) -> None:
        self.scene.lake.objects.delete(self.versions["q2"].key)

        plan = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(plan) == [UNCHANGED, UNREADABLE, UNCHANGED]
        assert plan.files[1].reason
        assert plan.target == INVENTORY_SCHEMA

    def test_reports_a_file_overwritten_since_its_receipt_as_unreadable(self) -> None:
        self.scene.put("q2.parquet", INVENTORY_FILE)

        plan = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(plan) == [UNCHANGED, UNREADABLE, UNCHANGED]
        assert plan.files[1].observed_fingerprint is None

    def test_leaves_the_receipts_as_they_were(self) -> None:
        self.scene.plan(RefreshLatest(4))

        quarantined = self.scene.lake.receipts.receipts_for_table(
            self.scene.ref, ReceiptStatus.QUARANTINED
        )
        assert [receipt.version.key for receipt in quarantined] == [
            self.versions["q2"].key,
            self.versions["q1"].key,
        ]


class TestPlanIntegrity:
    def test_reads_a_file_that_carries_a_checksum(self) -> None:
        scene = RefreshScene(sha256_contract(MANUAL))
        version = scene.put_with_checksum("quantity.parquet", QUANTITY_FILE)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.version.key == version.key
        assert file.outcome is MERGED
        assert plan.target == INVENTORY_WITH_QUANTITY

    def test_reports_a_file_without_a_checksum_as_unreadable(self) -> None:
        scene = RefreshScene(sha256_contract(MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.version.key == version.key
        assert file.outcome is UNREADABLE
        assert file.reason == RejectionReason.CHECKSUM_MISSING
        assert file.observed_fingerprint is None
        assert plan.target == INVENTORY_SCHEMA


class TestRefusals:
    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_a_table_missing_from_the_config(
        self, operation: Callable[[SchemaRefresh, TableRef, RefreshSource], object]
    ) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        version = scene.put("quantity.parquet", QUANTITY_FILE)

        with pytest.raises(RefreshError):
            operation(scene.refresh, UNKNOWN_TABLE, scene.from_files(version))

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_a_table_missing_from_the_catalog_without_creating_it(
        self, operation: Callable[[SchemaRefresh, TableRef, RefreshSource], object]
    ) -> None:
        contract = table_contract(evolution=ADDITIVE_BOOTSTRAP)
        scene = RefreshScene(contract, schema=None)
        version = scene.put("quantity.parquet", QUANTITY_FILE)

        with pytest.raises(RefreshError):
            operation(scene.refresh, scene.ref, scene.from_files(version))

        assert scene.lake.table(contract) is None

    @pytest.mark.parametrize("owner", [FOREIGN_OWNER, None], ids=["foreign", "none"])
    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_refuses_a_table_this_deployment_does_not_own(
        self,
        operation: Callable[[SchemaRefresh, TableRef, RefreshSource], object],
        owner: str | None,
    ) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL), owner=owner)
        version = scene.put("quantity.parquet", QUANTITY_FILE)
        before = scene.table()

        with pytest.raises(RefreshError):
            operation(scene.refresh, scene.ref, scene.from_files(version))

        assert scene.table() == before

    def test_apply_refuses_when_no_file_merges(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        blocked = scene.put("conflict.parquet", TEXT_ID_FILE)
        junk = scene.put("junk.parquet", NOT_PARQUET)
        before = scene.table()

        with pytest.raises(RefreshError):
            scene.apply(scene.from_files(blocked, junk))

        assert scene.table() == before
        assert scene.committer.refresh_calls == []
        assert scene.sink.attempts == []

    def test_apply_refuses_when_there_are_no_receipts_to_refresh_from(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))

        with pytest.raises(RefreshError):
            scene.apply(RefreshLatest(5))

        assert scene.committer.refresh_calls == []


class TestPlanLines:
    def test_describes_every_file_its_outcome_and_the_reasons(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        merged = scene.put("quantity.parquet", QUANTITY_FILE)
        blocked = scene.put("conflict.parquet", TEXT_ID_FILE)
        junk = scene.put("junk.parquet", NOT_PARQUET)
        plan = scene.plan(scene.from_files(merged, blocked, junk))

        lines = plan.lines()

        text = "\n".join(lines)
        for version, outcome in [
            (merged, MERGED),
            (blocked, BLOCKED),
            (junk, UNREADABLE),
        ]:
            assert any(
                version.key.uri in line and outcome.value in line for line in lines
            )
        assert QUANTITY_ADDED.describe() in text
        assert TEXT_ID_CONFLICT.describe() in text
        unreadable_reason = plan.files[2].reason
        assert unreadable_reason is not None
        assert unreadable_reason in text
