import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.partition_repair import RepairOutcome
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    change_id,
)
from crawlio.application.schema_refresh import RefreshError, RefreshFileOutcome
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope, EventType, SchemaQuarantined
from crawlio.domain.evolution import EvolutionOutcome, EvolutionPolicy, SchemaChange
from crawlio.domain.hive_types import NULL_TYPE
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeStatus, ReceiptStatus

from .application_fixtures import (
    INVENTORY_SCHEMA,
    MANUAL,
    NOW,
    Lake,
    csv_bytes,
    json_lines_bytes,
    resolved_changes,
    table_contract,
)
from .bottom_evidence_fixtures import (
    ARRAY_ELEMENT,
    BOTTOM_CASES,
    DEEP_CHAIN,
    EVERY_POSITION,
    MAP_VALUE,
    NO_MATCH_CASES,
    NULL_BACKED_EXTENSION,
    POLICIES,
    SCALAR,
    SEVERAL_SCALARS,
    STRUCT_FIELDS,
    UNKNOWN_READER_POLICIES,
    WRITABLE_BOTTOM_CASES,
    BottomCase,
    NoMatchCase,
    narrower,
    null_parquet_bytes,
)
from .empty_evidence_fixtures import INSPECTORS, REGION_VALUES, region_contract
from .empty_evidence_fixtures import Scene as FileScene
from .ingest_fixtures import (
    VALUES,
    RecordingReceipts,
    ingest_service,
    schema_of,
    type_counts,
    wrapped,
)
from .partition_repair_fixtures import VALUES as REPAIR_VALUES
from .partition_repair_fixtures import Scene as RepairScene
from .refresh_fixtures import (
    INVENTORY_WITH_PRICE,
    MANUAL_FOR_ATHENA,
    PRICE_FILE,
    RefreshScene,
    approving_contract_of,
    csv_contract,
    json_contract,
    outcomes_of,
)
from .typed_evidence_fixtures import BIGINT, change_lines_of
from .typed_evidence_fixtures import Scene as SchemaScene
from .typed_evidence_fixtures import schema_of as columns_of

CALLER_POLICIES = [
    *UNKNOWN_READER_POLICIES,
    pytest.param(MANUAL_FOR_ATHENA, id="manual-athena-v3"),
]
REPRESENTATIVE_CASES = [
    pytest.param(SCALAR, id="scalar"),
    pytest.param(ARRAY_ELEMENT, id="array-element"),
    pytest.param(STRUCT_FIELDS, id="struct-fields"),
    pytest.param(MAP_VALUE, id="map-value"),
    pytest.param(DEEP_CHAIN, id="deep-chain"),
    pytest.param(EVERY_POSITION, id="every-position"),
]
STORED_SCHEMA_MODES = [
    pytest.param(True, id="schema-stored"),
    pytest.param(False, id="schema-not-stored"),
]
OUTCOME_ACTED_ON = {
    CommitDecision.CREATED: EvolutionOutcome.CREATE,
    CommitDecision.EVOLVED: EvolutionOutcome.EVOLVE,
    CommitDecision.QUARANTINED: EvolutionOutcome.QUARANTINE,
    CommitDecision.TABLE_MISSING: EvolutionOutcome.QUARANTINE,
    CommitDecision.PROPOSED: EvolutionOutcome.UNCHANGED,
    CommitDecision.UNCHANGED: EvolutionOutcome.UNCHANGED,
}

ID_BOTTOM = columns_of(id=NULL_TYPE)
ID_BOTTOM_CHANGES = (narrower("id", BIGINT),)
ID_BOTTOM_BESIDE_A_NEW_NAME = columns_of(id=NULL_TYPE, extra=NULL_TYPE)
ID_BOTTOM_BESIDE_A_PARTITION_COLUMN = columns_of(id=NULL_TYPE, region=NULL_TYPE)
PARTITION_COLUMN_BOTTOM = columns_of(region=NULL_TYPE)
JSON_NULLS_NAMED_LIKE_COLUMNS = json_lines_bytes([{"id": None, "name": None}])
HEADER_ONLY_CSV = csv_bytes([], header=["id", "name"])


class IngestScene:
    def __init__(
        self,
        contract: TableContract,
        schema: Schema,
        values: PartitionValues = VALUES,
    ) -> None:
        self.contract = contract
        self.values = values
        self.lake = Lake.create()
        self.before = self.lake.create_table(contract, schema)
        self.receipts = RecordingReceipts(self.lake.receipts)

    def put(self, data: bytes) -> ObjectVersion:
        return self.lake.put_in_partition(self.contract, self.values, "a.parquet", data)

    def ingest(self, data: bytes) -> tuple[ObjectVersion, IngestOutcome]:
        version = self.put(data)
        event = self.lake.created(version)
        service = ingest_service(self.lake, self.contract, receipts=self.receipts)

        return version, service.handle_batch([event])[event]

    def published_types(self) -> dict[EventType, int]:
        return dict(type_counts(self.lake.sink.published))

    def registered_partitions(self) -> set[PartitionValues]:
        return self.lake.catalog_partition_values(self.contract)

    def schema(self) -> Schema:
        return schema_of(self.lake, self.contract)

    def decoded(self, version: ObjectVersion) -> Schema:
        inspector = INSPECTORS.for_contract(self.contract)

        return inspector.inspect(self.lake.objects.open(version)).schema

    def quarantine_envelope(
        self,
        bottoms: Schema,
        narrower_changes: tuple[SchemaChange, ...],
        version: ObjectVersion,
    ) -> Envelope:
        ref = self.before.ref
        quarantined = SchemaQuarantined(
            ref,
            change_id(ref, bottoms.fingerprint(), self.before.version_id),
            resolved_changes(self.contract, narrower_changes),
            version,
            NOW,
        )

        return wrapped(self.lake, quarantined, self.contract)


class TestCommitOfBottomsMatchingTheTable:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", BOTTOM_CASES)
    def test_quarantines_the_observation_and_leaves_the_table_untouched(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = SchemaScene(policy)
        before = scene.create_table(case.table)

        result = scene.commit(case.bottoms)

        assert result == SchemaCommit(
            CommitDecision.QUARANTINED,
            before,
            (
                SchemaQuarantined(
                    scene.ref,
                    scene.evolution_id(case.bottoms, before),
                    resolved_changes(scene.contract, case.narrower),
                    scene.sample,
                    NOW,
                ),
            ),
        )
        assert not result.decision.registers_data
        assert scene.table() == before

    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_records_one_quarantined_change_naming_the_narrower_changes(
        self, case: BottomCase
    ) -> None:
        scene = SchemaScene(MANUAL)
        scene.create_table(case.table)

        scene.commit(case.bottoms)

        [record] = scene.changes()
        assert record.status is ChangeStatus.QUARANTINED
        assert record.changes == resolved_changes(scene.contract, case.narrower)

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_decides_like_the_same_bottoms_beside_an_unchanged_typed_column(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        bare = SchemaScene(policy)
        bare.create_table(case.table)
        anchored = SchemaScene(policy)
        anchored.create_table(case.table)

        result = bare.commit(case.bottoms)

        assert result.decision is anchored.commit(case.bottoms_with_anchor).decision

    @pytest.mark.parametrize("policy", UNKNOWN_READER_POLICIES)
    def test_ignores_a_partition_column_next_to_the_matching_bottom(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = SchemaScene(policy)
        before = scene.create_table(SCALAR.table)

        result = scene.commit(ID_BOTTOM_BESIDE_A_PARTITION_COLUMN)

        assert result.decision is CommitDecision.QUARANTINED
        [quarantined] = result.events
        assert isinstance(quarantined, SchemaQuarantined)
        assert quarantined.changes == resolved_changes(
            scene.contract, ID_BOTTOM_CHANGES
        )
        assert scene.table() == before


class TestCommitOfBottomsThatMatchNothing:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", NO_MATCH_CASES)
    def test_leaves_the_table_unchanged_and_records_nothing(
        self, policy: EvolutionPolicy, case: NoMatchCase
    ) -> None:
        scene = SchemaScene(policy)
        before = scene.create_table(case.table)

        result = scene.commit(case.bottoms)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.table() == before
        assert scene.changes() == []

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_announces_a_missing_table_and_creates_nothing(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = SchemaScene(policy)

        result = scene.commit(case.bottoms)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(scene.sample),)
        )
        assert scene.table() is None
        assert scene.changes() == []


class TestFilesOfNullColumns:
    @pytest.mark.parametrize("case", WRITABLE_BOTTOM_CASES)
    def test_decode_to_the_bottoms_of_the_case(self, case: BottomCase) -> None:
        scene = IngestScene(table_contract(), case.table)

        version = scene.put(null_parquet_bytes(case.bottoms))

        assert scene.decoded(version) == case.bottoms

    @pytest.mark.parametrize("store_schema", STORED_SCHEMA_MODES)
    def test_decode_an_extension_over_the_null_type_to_the_same_bottoms(
        self, store_schema: bool
    ) -> None:
        scene = IngestScene(table_contract(), SEVERAL_SCALARS.table)
        data = null_parquet_bytes(
            SEVERAL_SCALARS.bottoms, NULL_BACKED_EXTENSION, store_schema=store_schema
        )

        version = scene.put(data)

        assert scene.decoded(version) == SEVERAL_SCALARS.bottoms


class TestIngestOfBottomsMatchingTheTable:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", WRITABLE_BOTTOM_CASES)
    def test_quarantines_the_object_without_registering_its_partition(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = IngestScene(table_contract(evolution=policy), case.table)

        version, outcome = scene.ingest(null_parquet_bytes(case.bottoms))

        assert outcome is IngestOutcome.QUARANTINED
        assert scene.registered_partitions() == set()
        assert scene.schema() == case.table
        assert scene.published_types() == {EventType.SCHEMA_QUARANTINED: 1}
        assert scene.receipts.statuses == {version: ReceiptStatus.QUARANTINED}

    @pytest.mark.parametrize("policy", UNKNOWN_READER_POLICIES)
    @pytest.mark.parametrize("case", WRITABLE_BOTTOM_CASES)
    def test_publishes_a_schema_quarantined_carrying_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = IngestScene(table_contract(evolution=policy), case.table)

        version, _ = scene.ingest(null_parquet_bytes(case.bottoms))

        assert scene.lake.sink.published == (
            scene.quarantine_envelope(case.bottoms, case.narrower, version),
        )

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("store_schema", STORED_SCHEMA_MODES)
    def test_quarantines_an_extension_over_the_null_type_like_a_plain_null(
        self, policy: EvolutionPolicy, store_schema: bool
    ) -> None:
        case = SEVERAL_SCALARS
        scene = IngestScene(table_contract(evolution=policy), case.table)
        data = null_parquet_bytes(
            case.bottoms, NULL_BACKED_EXTENSION, store_schema=store_schema
        )

        version, outcome = scene.ingest(data)

        assert outcome is IngestOutcome.QUARANTINED
        assert scene.registered_partitions() == set()
        assert scene.lake.sink.published == (
            scene.quarantine_envelope(case.bottoms, case.narrower, version),
        )

    @pytest.mark.parametrize("policy", UNKNOWN_READER_POLICIES)
    def test_quarantines_only_for_the_bottom_that_matches_beside_one_that_does_not(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = IngestScene(table_contract(evolution=policy), SCALAR.table)

        version, outcome = scene.ingest(null_parquet_bytes(ID_BOTTOM_BESIDE_A_NEW_NAME))

        assert outcome is IngestOutcome.QUARANTINED
        assert scene.lake.sink.published == (
            scene.quarantine_envelope(
                ID_BOTTOM_BESIDE_A_NEW_NAME, ID_BOTTOM_CHANGES, version
            ),
        )

    @pytest.mark.parametrize("policy", UNKNOWN_READER_POLICIES)
    def test_quarantines_beside_a_null_partition_column_of_the_layout(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = IngestScene(region_contract(policy), SCALAR.table, REGION_VALUES)

        _, outcome = scene.ingest(
            null_parquet_bytes(ID_BOTTOM_BESIDE_A_PARTITION_COLUMN)
        )

        assert outcome is IngestOutcome.QUARANTINED
        assert scene.registered_partitions() == set()


class TestIngestOfBottomsThatMatchNothing:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", NO_MATCH_CASES)
    def test_registers_the_partition_and_leaves_the_table_unchanged(
        self, policy: EvolutionPolicy, case: NoMatchCase
    ) -> None:
        scene = IngestScene(table_contract(evolution=policy), case.table)

        version, outcome = scene.ingest(null_parquet_bytes(case.bottoms))

        assert outcome is IngestOutcome.REGISTERED
        assert scene.registered_partitions() == {VALUES}
        assert scene.schema() == case.table
        assert scene.published_types() == {EventType.PARTITION_AVAILABLE: 1}
        assert scene.receipts.statuses == {version: ReceiptStatus.COMMITTED}

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    def test_registers_a_null_column_named_like_a_partition_column(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = IngestScene(region_contract(policy), INVENTORY_SCHEMA, REGION_VALUES)

        _, outcome = scene.ingest(null_parquet_bytes(PARTITION_COLUMN_BOTTOM))

        assert outcome is IngestOutcome.REGISTERED
        assert scene.registered_partitions() == {REGION_VALUES}
        assert scene.schema() == INVENTORY_SCHEMA


class TestIngestOfFormatsThatNeverProduceBottoms:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    def test_registers_json_nulls_named_like_table_columns(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = RefreshScene(json_contract(policy))
        version = scene.put("a.json", JSON_NULLS_NAMED_LIKE_COLUMNS)

        scene.ingest(version)

        assert type_counts(scene.lake.sink.published) == {
            EventType.PARTITION_AVAILABLE: 1
        }
        assert scene.lake.catalog_partition_values(scene.contract) == {VALUES}
        assert scene.table().schema == INVENTORY_SCHEMA

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    def test_registers_a_header_only_csv_named_like_table_columns(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = RefreshScene(csv_contract(policy))
        version = scene.put("a.csv", HEADER_ONLY_CSV)

        scene.ingest(version)

        assert type_counts(scene.lake.sink.published) == {
            EventType.PARTITION_AVAILABLE: 1
        }
        assert scene.lake.catalog_partition_values(scene.contract) == {VALUES}
        assert scene.table().schema == INVENTORY_SCHEMA


class TestRefreshOfBottomsMatchingTheTable:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", WRITABLE_BOTTOM_CASES)
    def test_blocks_the_file_and_names_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = table_contract(evolution=policy)
        scene = RefreshScene(contract, schema=case.table)
        version = scene.put("bottoms.parquet", null_parquet_bytes(case.bottoms))

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is RefreshFileOutcome.BLOCKED
        assert file.changes == resolved_changes(
            approving_contract_of(contract), case.narrower
        )
        assert file.reason == "; ".join(change.describe() for change in case.narrower)
        assert file.merges is False
        assert file.approves is False
        assert plan.target == case.table
        assert plan.changes_schema is False

    def test_applies_the_files_that_merge_and_leaves_the_blocked_one_out(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        blocked = scene.put("bottoms.parquet", null_parquet_bytes(ID_BOTTOM))
        merged = scene.put("price.parquet", PRICE_FILE)

        result = scene.apply(scene.from_files(blocked, merged))

        assert outcomes_of(result.plan) == [
            RefreshFileOutcome.BLOCKED,
            RefreshFileOutcome.MERGED,
        ]
        assert scene.table().schema == INVENTORY_WITH_PRICE

    def test_refuses_without_touching_anything_when_every_file_is_blocked(self) -> None:
        scene = RefreshScene(table_contract(evolution=MANUAL))
        blocked = scene.put("bottoms.parquet", null_parquet_bytes(ID_BOTTOM))
        before = scene.table()

        with pytest.raises(RefreshError):
            scene.apply(scene.from_files(blocked))

        assert scene.table() == before
        assert scene.committer.refresh_calls == []
        assert scene.changes() == []
        assert scene.sink.attempts == []


class TestRefreshOfBottomsThatMatchNothing:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", NO_MATCH_CASES)
    def test_keeps_the_file_unchanged_and_approving(
        self, policy: EvolutionPolicy, case: NoMatchCase
    ) -> None:
        scene = RefreshScene(table_contract(evolution=policy), schema=case.table)
        version = scene.put("bottoms.parquet", null_parquet_bytes(case.bottoms))

        plan = scene.plan(scene.from_files(version))

        [file] = plan.files
        assert file.outcome is RefreshFileOutcome.UNCHANGED
        assert file.observed_fingerprint == case.bottoms.fingerprint()
        assert file.changes == ()
        assert file.merges is True
        assert file.approves is True
        assert plan.target == case.table
        assert plan.changes_schema is False


class TestExplainOfBottomsMatchingTheTable:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", BOTTOM_CASES)
    def test_explains_a_quarantine_naming_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = SchemaScene(policy)
        scene.create_table(case.table)

        explanation = scene.explain(case.bottoms)

        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == case.narrower
        assert explanation.applied == ()
        assert explanation.proposed == ()
        assert explanation.ignored == ()
        assert change_lines_of(explanation) == [
            f"! blocking: {change.describe()}" for change in case.narrower
        ]

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_explains_what_the_committer_does(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        committing = SchemaScene(policy)
        committing.create_table(case.table)
        explaining = SchemaScene(policy)
        explaining.create_table(case.table)

        commit = committing.commit(case.bottoms)

        explanation = explaining.explain(case.bottoms)
        assert explanation.decision is OUTCOME_ACTED_ON[commit.decision]

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", WRITABLE_BOTTOM_CASES)
    def test_explains_a_quarantine_for_the_file_it_reads(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = FileScene(policy)
        scene.create_table(case.table)
        sample = scene.put("a.parquet", null_parquet_bytes(case.bottoms))

        explanation = scene.explain(sample)

        assert explanation.partition == REGION_VALUES
        assert explanation.observed == case.bottoms
        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == case.narrower

    @pytest.mark.parametrize("store_schema", STORED_SCHEMA_MODES)
    def test_explains_a_quarantine_for_an_extension_over_the_null_type(
        self, store_schema: bool
    ) -> None:
        case = SEVERAL_SCALARS
        scene = FileScene(MANUAL)
        scene.create_table(case.table)
        data = null_parquet_bytes(
            case.bottoms, NULL_BACKED_EXTENSION, store_schema=store_schema
        )
        sample = scene.put("a.parquet", data)

        explanation = scene.explain(sample)

        assert explanation.observed == case.bottoms
        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == case.narrower


class TestExplainOfBottomsThatMatchNothing:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", NO_MATCH_CASES)
    def test_explains_an_unchanged_table_without_any_change_lines(
        self, policy: EvolutionPolicy, case: NoMatchCase
    ) -> None:
        scene = SchemaScene(policy)
        scene.create_table(case.table)

        explanation = scene.explain(case.bottoms)

        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert change_lines_of(explanation) == []


class TestPartitionRepairOfBottoms:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_holds_back_a_partition_whose_object_matches_the_table(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = RepairScene(table_contract(evolution=policy))
        before = scene.create_table(case.table)
        sample = scene.put_data("a.parquet", null_parquet_bytes(case.bottoms))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        quarantined = SchemaQuarantined(
            scene.ref,
            change_id(scene.ref, case.bottoms.fingerprint(), before.version_id),
            resolved_changes(scene.contract, case.narrower),
            sample,
            NOW,
        )
        assert outcome is RepairOutcome.QUARANTINED
        assert scene.table() == before
        assert scene.catalog_locations() == {}
        assert scene.partition_state() is None
        assert scene.published() == (scene.envelope(quarantined),)

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", NO_MATCH_CASES)
    def test_registers_a_partition_whose_object_matches_nothing(
        self, policy: EvolutionPolicy, case: NoMatchCase
    ) -> None:
        scene = RepairScene(table_contract(evolution=policy))
        before = scene.create_table(case.table)
        scene.put_data("a.parquet", null_parquet_bytes(case.bottoms))

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        assert outcome is RepairOutcome.REGISTERED
        assert scene.table() == before
        assert scene.catalog_locations() == {REPAIR_VALUES: scene.directory()}


class TestTheNonEmptyTwinAtEveryCaller:
    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_commit_quarantines_with_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = SchemaScene(policy)
        before = scene.create_table(case.table)

        result = scene.commit(case.bottoms_with_anchor)

        assert result == SchemaCommit(
            CommitDecision.QUARANTINED,
            before,
            (
                SchemaQuarantined(
                    scene.ref,
                    scene.evolution_id(case.bottoms_with_anchor, before),
                    resolved_changes(scene.contract, case.narrower),
                    scene.sample,
                    NOW,
                ),
            ),
        )

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_ingest_publishes_the_quarantine_without_registering(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = IngestScene(table_contract(evolution=policy), case.table)

        version, outcome = scene.ingest(null_parquet_bytes(case.bottoms_with_anchor))

        assert outcome is IngestOutcome.QUARANTINED
        assert scene.registered_partitions() == set()
        assert scene.lake.sink.published == (
            scene.quarantine_envelope(case.bottoms_with_anchor, case.narrower, version),
        )

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_refresh_blocks_the_file_with_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = table_contract(evolution=policy)
        scene = RefreshScene(contract, schema=case.table)
        data = null_parquet_bytes(case.bottoms_with_anchor)
        version = scene.put("bottoms.parquet", data)

        [file] = scene.plan(scene.from_files(version)).files

        assert file.outcome is RefreshFileOutcome.BLOCKED
        assert file.changes == resolved_changes(
            approving_contract_of(contract), case.narrower
        )
        assert file.reason == "; ".join(change.describe() for change in case.narrower)

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_explain_quarantines_with_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = SchemaScene(policy)
        scene.create_table(case.table)

        explanation = scene.explain(case.bottoms_with_anchor)

        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == case.narrower
        assert change_lines_of(explanation) == [
            f"! blocking: {change.describe()}" for change in case.narrower
        ]

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_explain_of_the_file_it_reads_quarantines_with_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = FileScene(policy)
        scene.create_table(case.table)
        sample = scene.put("a.parquet", null_parquet_bytes(case.bottoms_with_anchor))

        explanation = scene.explain(sample)

        assert explanation.partition == REGION_VALUES
        assert explanation.observed == case.bottoms_with_anchor
        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == case.narrower

    @pytest.mark.parametrize("policy", CALLER_POLICIES)
    @pytest.mark.parametrize("case", REPRESENTATIVE_CASES)
    def test_repair_holds_the_partition_back_with_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        scene = RepairScene(table_contract(evolution=policy))
        before = scene.create_table(case.table)
        data = null_parquet_bytes(case.bottoms_with_anchor)
        sample = scene.put_data("a.parquet", data)

        outcome = scene.apply(scene.item(ReconcileAction.REGISTER))

        quarantined = SchemaQuarantined(
            scene.ref,
            change_id(
                scene.ref, case.bottoms_with_anchor.fingerprint(), before.version_id
            ),
            resolved_changes(scene.contract, case.narrower),
            sample,
            NOW,
        )
        assert outcome is RepairOutcome.QUARANTINED
        assert scene.published() == (scene.envelope(quarantined),)
