import re
from dataclasses import replace

import pyarrow as pa
import pytest
from crawlio.application.explain import Explainer, ExplainError, Explanation
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.config.registry import ResolutionKind
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.evolution import ChangeKind, EvolutionOutcome, SchemaChange
from crawlio.domain.file_format import CsvFormat, InspectionLimits, JsonFormat
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.formats.arrow_footer import PyArrowFooterDecoder

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    BUCKET,
    DATABASE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    STRICT,
    UNPARTITIONED_LAYOUT,
    Lake,
    csv_bytes,
    json_lines_bytes,
    parquet_bytes,
    partition_key,
    table_contract,
    table_ref_of,
)

HOURLY_VALUES = ("2026", "10", "28", "15")
PART_FILE = "part-0.parquet"
PART_KEY = (
    "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=28/"
    "arrivalHour=15/part-0.parquet"
)
INVENTORY_REF = TableRef(DATABASE, "inventory")
STRING = PrimitiveType("string")
INT = PrimitiveType("int")
BIGINT = PrimitiveType("bigint")

QUANTITY_ADDED = SchemaChange(ChangeKind.COLUMN_ADDED, "quantity", None, INT)
QUANTITY_MISSING = SchemaChange(ChangeKind.COLUMN_MISSING, "quantity", INT, None)
NAME_CONFLICT = SchemaChange(ChangeKind.TYPE_CONFLICT, "name", STRING, BIGINT)

QUANTITY_ARROW_SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64()),
        pa.field("name", pa.string()),
        pa.field("quantity", pa.int32()),
    ]
)
INVENTORY_FILE = parquet_bytes({"id": [1, 2, 3], "name": ["a", "b", "c"]})
INVENTORY_WITH_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]}, QUANTITY_ARROW_SCHEMA
)
NAME_AS_NUMBER_FILE = parquet_bytes({"id": [1, 2, 3], "name": [10, 20, 30]})
NAME_AS_NUMBER_WITH_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": [10, 20], "quantity": [5, 6]},
    pa.schema(
        [
            pa.field("id", pa.int64()),
            pa.field("name", pa.int64()),
            pa.field("quantity", pa.int32()),
        ]
    ),
)
NOT_PARQUET_FILE = b"this is not a parquet file"

RATES_SCHEMA = Schema((Column.of("currency", "string"), Column.of("rate", "double")))
RATES_FILE = parquet_bytes({"currency": ["usd", "eur"], "rate": [1.0, 0.9]})


def explainer_for(lake: Lake, *contracts: TableContract) -> Explainer:
    return Explainer(
        lake.registry(*contracts),
        lake.objects,
        InspectorFactory(PyArrowFooterDecoder()),
        lake.owned,
    )


def put_data_object(
    lake: Lake, contract: TableContract, data: bytes, file_name: str = PART_FILE
) -> ObjectKey:
    return lake.put_in_partition(contract, HOURLY_VALUES, file_name, data).key


class TestExplainLocatedObjects:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_object_matching_the_catalog_schema_is_explained_as_unchanged(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_SCHEMA,
            record_count=RecordCount.exact(3),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            owned=True,
        )

    def test_additive_policy_lists_a_new_column_as_an_applied_change(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_WITH_QUANTITY,
            record_count=RecordCount.exact(2),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
            decision=EvolutionOutcome.EVOLVE,
            applied=(QUANTITY_ADDED,),
            owned=True,
        )

    def test_manual_policy_lists_a_new_column_as_proposed_and_leaves_the_decision_unchanged(
        self,
    ) -> None:
        contract = table_contract(evolution=MANUAL)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_WITH_QUANTITY,
            record_count=RecordCount.exact(2),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            proposed=(QUANTITY_ADDED,),
            owned=True,
        )

    def test_strict_policy_lists_a_type_conflict_as_blocking(self) -> None:
        contract = table_contract(evolution=STRICT)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NAME_AS_NUMBER_FILE)
        observed = Schema((Column.of("id", "bigint"), Column.of("name", "bigint")))

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=observed,
            record_count=RecordCount.exact(3),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=observed.fingerprint(),
            decision=EvolutionOutcome.QUARANTINE,
            blocking=(NAME_CONFLICT,),
            owned=True,
        )

    def test_strict_policy_lists_a_new_column_as_blocking(self) -> None:
        contract = table_contract(evolution=STRICT)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == (QUANTITY_ADDED,)
        assert explanation.applied == ()
        assert explanation.proposed == ()

    def test_a_blocking_conflict_turns_an_additive_new_column_into_a_proposed_change(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NAME_AS_NUMBER_WITH_QUANTITY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.applied == ()
        assert explanation.proposed == (QUANTITY_ADDED,)
        assert explanation.blocking == (NAME_CONFLICT,)
        assert explanation.ignored == ()

    def test_a_column_missing_from_the_object_is_listed_as_ignored(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract, INVENTORY_WITH_QUANTITY)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_SCHEMA,
            record_count=RecordCount.exact(3),
            catalog_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
            observed_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            ignored=(QUANTITY_MISSING,),
            owned=True,
        )

    def test_explaining_the_same_object_twice_gives_the_same_explanation(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)
        explainer = explainer_for(self.lake, contract)

        first = explainer.explain(key)
        second = explainer.explain(key)

        assert first == second


class TestExplainMissingTable:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_bootstrap_policy_explains_a_missing_table_as_a_create_decision(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE_BOOTSTRAP)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_SCHEMA,
            record_count=RecordCount.exact(3),
            catalog_fingerprint=None,
            observed_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            decision=EvolutionOutcome.CREATE,
            owned=None,
        )

    def test_policy_without_bootstrap_explains_a_missing_table_as_quarantine(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_SCHEMA,
            record_count=RecordCount.exact(3),
            catalog_fingerprint=None,
            observed_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            decision=EvolutionOutcome.QUARANTINE,
            owned=None,
        )


class TestExplainOwnership:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_table_owned_by_another_deployment_is_explained_as_not_owned(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract, owner="other-prod")
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=INVENTORY_WITH_QUANTITY,
            record_count=RecordCount.exact(2),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
            decision=EvolutionOutcome.EVOLVE,
            applied=(QUANTITY_ADDED,),
            owned=False,
        )

    @pytest.mark.parametrize("owner", [None, "example-prod-eu", "Example-Prod"])
    def test_table_without_this_deployment_as_owner_is_explained_as_not_owned(
        self, owner: str | None
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract, owner=owner)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.owned is False
        assert explanation.decision is EvolutionOutcome.UNCHANGED


class TestExplainObjectsCrawlioIgnores:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    @pytest.mark.parametrize(
        "key",
        [
            ObjectKey(BUCKET, "lake/reports/part-0.parquet"),
            ObjectKey("example-other", "lake/inventory/part-0.parquet"),
        ],
    )
    def test_object_outside_every_contract_is_explained_as_untracked(
        self, key: ObjectKey
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        self.lake.put(key, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(key=key, resolution=ResolutionKind.UNTRACKED)

    def test_untracked_object_missing_from_the_store_is_still_explained_as_untracked(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        key = ObjectKey(BUCKET, "lake/reports/part-0.parquet")

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(key=key, resolution=ResolutionKind.UNTRACKED)

    def test_object_matching_an_exclude_pattern_is_explained_as_excluded(self) -> None:
        contract = table_contract(evolution=ADDITIVE, exclude=("staging/**",))
        self.lake.create_table(contract)
        key = ObjectKey(BUCKET, "lake/inventory/staging/part-0.parquet")
        self.lake.put(key, NOT_PARQUET_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key, resolution=ResolutionKind.EXCLUDED, table=INVENTORY_REF
        )

    @pytest.mark.parametrize("file_name", ["_SUCCESS", "_temporary/part-0.parquet", ""])
    def test_hidden_object_is_explained_as_hidden(self, file_name: str) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NOT_PARQUET_FILE, file_name)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key, resolution=ResolutionKind.HIDDEN, table=INVENTORY_REF
        )

    @pytest.mark.parametrize(
        ("relative", "reason"),
        [
            ("stray.parquet", "expected 4 partition segments in 'stray.parquet'"),
            (
                "arrivalYear=abcd/arrivalMonth=10/arrivalDay=28/arrivalHour=15/"
                "part-0.parquet",
                "segment 'arrivalYear=abcd' does not match "
                "'arrivalYear={value}' for 'arrivalyear'",
            ),
        ],
    )
    def test_object_outside_the_layout_is_explained_as_misplaced_with_the_reason(
        self, relative: str, reason: str
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = ObjectKey(BUCKET, f"lake/inventory/{relative}")
        self.lake.put(key, NOT_PARQUET_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LAYOUT_VIOLATION,
            table=INVENTORY_REF,
            reason=reason,
        )


class TestExplainUnreadableObjects:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    @pytest.mark.parametrize(
        ("data", "reason"),
        [
            (NOT_PARQUET_FILE, f"{PART_KEY} is not a parquet file"),
            (b"", f"{PART_KEY} is too small to be a parquet file: 0 bytes"),
        ],
    )
    def test_corrupt_object_is_explained_with_the_inspection_error_and_no_decision(
        self, data: bytes, reason: str
    ) -> None:
        contract = table_contract(evolution=ADDITIVE_BOOTSTRAP)
        key = put_data_object(self.lake, contract, data)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            reason=reason,
        )

    def test_corrupt_object_of_an_existing_table_has_a_reason_and_no_decision(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NOT_PARQUET_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.reason is not None
        assert explanation.decision is None
        assert explanation.observed is None
        assert explanation.observed_fingerprint is None
        assert explanation.record_count is None

    def test_located_object_missing_from_the_store_raises_an_explain_error(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = partition_key(contract, HOURLY_VALUES, PART_FILE)

        with pytest.raises(ExplainError, match=re.escape(key.uri)):
            explainer_for(self.lake, contract).explain(key)

    def test_located_object_missing_beside_other_objects_raises_an_explain_error(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        put_data_object(self.lake, contract, INVENTORY_FILE, "part-1.parquet")
        put_data_object(self.lake, contract, INVENTORY_FILE, "part-0.parquet.bak")
        key = partition_key(contract, HOURLY_VALUES, PART_FILE)

        with pytest.raises(ExplainError, match=re.escape(key.uri)):
            explainer_for(self.lake, contract).explain(key)


class TestExplainObjectSelection:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_object_is_picked_by_its_exact_key_among_its_partition_siblings(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        put_data_object(self.lake, contract, INVENTORY_FILE, "part-1.parquet.bak")
        put_data_object(self.lake, contract, INVENTORY_FILE, "part-0.parquet")
        key = put_data_object(
            self.lake, contract, INVENTORY_WITH_QUANTITY_FILE, "part-1.parquet"
        )

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.observed == INVENTORY_WITH_QUANTITY
        assert explanation.record_count == RecordCount.exact(2)
        assert explanation.applied == (QUANTITY_ADDED,)

    def test_object_with_the_same_name_in_another_partition_is_not_mistaken_for_it(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        self.lake.put_in_partition(
            contract,
            ("2026", "10", "28", "14"),
            PART_FILE,
            INVENTORY_WITH_QUANTITY_FILE,
        )
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.partition == HOURLY_VALUES
        assert explanation.observed == INVENTORY_SCHEMA
        assert explanation.decision is EvolutionOutcome.UNCHANGED

    def test_object_of_an_unpartitioned_table_is_explained_with_empty_partition_values(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE, layout=UNPARTITIONED_LAYOUT)
        self.lake.create_table(contract)
        key = self.lake.put_in_partition(contract, (), PART_FILE, INVENTORY_FILE).key

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=(),
            observed=INVENTORY_SCHEMA,
            record_count=RecordCount.exact(3),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            owned=True,
        )

    def test_object_is_explained_against_the_table_of_the_contract_that_owns_it(
        self,
    ) -> None:
        inventory = table_contract("inventory", evolution=ADDITIVE)
        rates = table_contract("rates", evolution=ADDITIVE)
        self.lake.create_table(inventory)
        self.lake.create_table(rates, RATES_SCHEMA)
        key = put_data_object(self.lake, rates, RATES_FILE)

        explanation = explainer_for(self.lake, inventory, rates).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=table_ref_of(rates),
            partition=HOURLY_VALUES,
            observed=RATES_SCHEMA,
            record_count=RecordCount.exact(2),
            catalog_fingerprint=RATES_SCHEMA.fingerprint(),
            observed_fingerprint=RATES_SCHEMA.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            owned=True,
        )


class TestExplainTextFormats:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_json_lines_object_compares_a_number_in_a_string_column_leniently(
        self,
    ) -> None:
        contract = table_contract(evolution=STRICT, file_format=JsonFormat())
        self.lake.create_table(contract)
        key = put_data_object(
            self.lake,
            contract,
            json_lines_bytes([{"id": 1, "name": 5}, {"id": 2, "name": 6}]),
            "part-0.json",
        )
        observed = Schema((Column.of("id", "bigint"), Column.of("name", "bigint")))

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=observed,
            record_count=RecordCount.exact(2),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=observed.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            owned=True,
        )

    def test_csv_object_with_a_renamed_header_is_compared_by_position(self) -> None:
        contract = table_contract(
            evolution=MANUAL, file_format=CsvFormat(), baseline=INVENTORY_SCHEMA
        )
        self.lake.create_table(contract)
        key = put_data_object(
            self.lake,
            contract,
            csv_bytes([["1", "a"], ["2", "b"]], header=["id", "title"]),
            "part-0.csv",
        )
        observed = Schema((Column.of("id", "bigint"), Column.of("title", "string")))

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation == Explanation(
            key=key,
            resolution=ResolutionKind.LOCATED,
            table=INVENTORY_REF,
            partition=HOURLY_VALUES,
            observed=observed,
            record_count=RecordCount.exact(2),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=observed.fingerprint(),
            decision=EvolutionOutcome.QUARANTINE,
            blocking=(
                SchemaChange(ChangeKind.POSITION_MISMATCH, "name", STRING, STRING),
            ),
            owned=True,
        )


class TestExplainIsReadOnly:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_explaining_an_object_that_would_evolve_the_table_writes_nothing(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        table_before = self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        explainer_for(self.lake, contract).explain(key)

        assert self.lake.table(contract) == table_before
        assert self.lake.catalog_partition_values(contract) == set()
        self.assert_no_state_or_events_were_written(INVENTORY_WITH_QUANTITY)

    def test_explaining_an_object_of_a_missing_table_creates_no_table(self) -> None:
        contract = table_contract(evolution=ADDITIVE_BOOTSTRAP)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        explainer_for(self.lake, contract).explain(key)

        assert self.lake.table(contract) is None
        self.assert_no_state_or_events_were_written(INVENTORY_SCHEMA)

    def test_explaining_a_quarantined_object_writes_nothing(self) -> None:
        contract = table_contract(evolution=STRICT)
        table_before = self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NAME_AS_NUMBER_FILE)

        explainer_for(self.lake, contract).explain(key)

        assert self.lake.table(contract) == table_before
        self.assert_no_state_or_events_were_written(
            Schema((Column.of("id", "bigint"), Column.of("name", "bigint")))
        )

    def assert_no_state_or_events_were_written(self, observed: Schema) -> None:
        assert list(self.lake.state.changes(INVENTORY_REF)) == []
        assert (
            self.lake.state.remembered_schema(INVENTORY_REF, observed.fingerprint())
            is None
        )
        assert self.lake.state.find_partition(INVENTORY_REF, HOURLY_VALUES) is None
        assert list(self.lake.table_versions.list_versions(INVENTORY_REF)) == []
        assert self.lake.sink.published == ()


class TestExplanationLines:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    def test_located_object_that_evolves_the_table_is_rendered_line_by_line(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert lines == (
            "object: s3://example-lake/lake/inventory/arrivalYear=2026/"
            "arrivalMonth=10/arrivalDay=28/arrivalHour=15/part-0.parquet",
            "resolution: located",
            "table: example_db.inventory",
            "partition: 2026/10/28/15",
            "observed: id bigint, name string, quantity int",
            "records: 2 (exact)",
            "decision: evolve",
            "+ applied: column_added quantity (- -> int)",
        )

    def test_untracked_object_is_rendered_as_its_key_and_resolution_only(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        key = ObjectKey(BUCKET, "lake/reports/part-0.parquet")

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert lines == (
            "object: s3://example-lake/lake/reports/part-0.parquet",
            "resolution: untracked",
        )

    def test_several_changes_of_one_kind_are_rendered_one_line_each_in_order(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract, Schema((Column.of("id", "bigint"),)))
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert lines[-2:] == (
            "+ applied: column_added name (- -> string)",
            "+ applied: column_added quantity (- -> int)",
        )

    def test_proposed_changes_are_rendered_as_proposed_lines(self) -> None:
        contract = table_contract(evolution=MANUAL)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, INVENTORY_WITH_QUANTITY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "decision: unchanged" in lines
        assert "~ proposed: column_added quantity (- -> int)" in lines

    def test_blocking_changes_are_rendered_as_blocking_lines(self) -> None:
        contract = table_contract(evolution=STRICT)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NAME_AS_NUMBER_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "decision: quarantine" in lines
        assert "! blocking: type_conflict name (string -> bigint)" in lines

    def test_ignored_changes_are_rendered_as_ignored_lines(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract, INVENTORY_WITH_QUANTITY)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "- ignored: column_missing quantity (int -> -)" in lines

    def test_table_owned_by_another_deployment_adds_an_owned_no_line(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract, owner="other-prod")
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "owned: no" in lines

    def test_owned_table_and_missing_table_have_no_owned_line(self) -> None:
        owned_contract = table_contract("inventory", evolution=ADDITIVE)
        missing_contract = table_contract("rates", evolution=ADDITIVE_BOOTSTRAP)
        self.lake.create_table(owned_contract)
        owned_key = put_data_object(self.lake, owned_contract, INVENTORY_FILE)
        missing_key = put_data_object(self.lake, missing_contract, RATES_FILE)
        explainer = explainer_for(self.lake, owned_contract, missing_contract)

        owned_lines = explainer.explain(owned_key).lines()
        missing_lines = explainer.explain(missing_key).lines()

        assert not any(line.startswith("owned:") for line in owned_lines)
        assert not any(line.startswith("owned:") for line in missing_lines)

    def test_missing_table_is_rendered_with_its_create_decision(self) -> None:
        contract = table_contract(evolution=ADDITIVE_BOOTSTRAP)
        key = put_data_object(self.lake, contract, INVENTORY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "decision: create" in lines
        assert "observed: id bigint, name string" in lines
        assert "records: 3 (exact)" in lines

    def test_misplaced_object_is_rendered_with_its_reason_and_no_inspection(
        self,
    ) -> None:
        contract = table_contract(evolution=ADDITIVE)
        key = ObjectKey(BUCKET, "lake/inventory/stray.parquet")
        self.lake.put(key, NOT_PARQUET_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "resolution: layout_violation" in lines
        assert "table: example_db.inventory" in lines
        assert "reason: expected 4 partition segments in 'stray.parquet'" in lines
        assert not any(line.startswith(("decision:", "observed:")) for line in lines)

    def test_excluded_object_is_rendered_with_its_table_and_no_partition(self) -> None:
        contract = table_contract(evolution=ADDITIVE, exclude=("staging/**",))
        key = ObjectKey(BUCKET, "lake/inventory/staging/part-0.parquet")
        self.lake.put(key, INVENTORY_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert "resolution: excluded" in lines
        assert "table: example_db.inventory" in lines
        assert not any(line.startswith("partition:") for line in lines)

    def test_csv_object_without_a_complete_record_in_its_head_is_rendered_with_unknown_records(
        self,
    ) -> None:
        contract = replace(
            table_contract(
                evolution=MANUAL,
                file_format=CsvFormat(header_lines=0),
                baseline=INVENTORY_SCHEMA,
            ),
            inspection=InspectionLimits(text_head_bytes=100, exact_count_max_bytes=200),
        )
        self.lake.create_table(contract)
        data = ("Z" * 150 + ",1\n" + "x,1\n" * 30).encode()
        key = put_data_object(self.lake, contract, data, "part-0.csv")

        explanation = explainer_for(self.lake, contract).explain(key)

        assert explanation.record_count == RecordCount.unknown()
        assert "records: unknown" in explanation.lines()

    def test_corrupt_object_is_rendered_with_its_reason_and_no_decision(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = put_data_object(self.lake, contract, NOT_PARQUET_FILE)

        lines = explainer_for(self.lake, contract).explain(key).lines()

        assert f"reason: {PART_KEY} is not a parquet file" in lines
        assert not any(line.startswith("decision:") for line in lines)
