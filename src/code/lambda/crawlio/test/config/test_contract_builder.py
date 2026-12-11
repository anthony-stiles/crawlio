import json
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from crawlio.config.contracts import ContractBuilder
from crawlio.config.errors import ConfigError, ConfigProblem
from crawlio.config.loader import ConfigLoader
from crawlio.config.registry import ContractRegistry, LocatedObject
from crawlio.domain.contract import IntegrityMode, TableContract, TableMode
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    ResolutionMode,
    SchemaChange,
)
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    FileFormat,
    InspectionLimits,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.layout import (
    LayoutMismatch,
    PartitionKey,
    PartitionLayout,
    S3Location,
)
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column, Schema
from hypothesis import given, settings
from hypothesis import strategies as st

JsonObject = dict[str, object]

DEPLOYMENT = "example-dev"
DATABASE = "example_lake"
BUCKET = "example-lake"

PARQUET_TABLE: JsonObject = {
    "name": "inventory",
    "location": f"s3://{BUCKET}/lake/inventory/",
    "format": {"type": "parquet"},
}
RATE_COLUMNS: list[JsonObject] = [
    {"name": "comp_cd", "type": "string"},
    {"name": "rate", "type": "double"},
]
RATE_BASELINE = Schema((Column.of("comp_cd", "string"), Column.of("rate", "double")))

ARRIVAL_YEAR = PartitionKey("arrivalyear", "arrivalYear={value}", r"\d{4}")
ARRIVAL_MONTH = PartitionKey("arrivalmonth", "arrivalMonth={value}", r"\d{2}")
ARRIVAL_DAY = PartitionKey("arrivalday", "arrivalDay={value}", r"\d{2}")
ARRIVAL_HOUR = PartitionKey("arrivalhour", "arrivalHour={value}", r"\d{2}")
YEAR_AND_MONTH_KEYS: list[JsonObject] = [
    {"name": "arrivalyear", "segment": "arrivalYear={value}", "pattern": r"\d{4}"},
    {"name": "arrivalmonth", "segment": "arrivalMonth={value}", "pattern": r"\d{2}"},
]
DAY_KEYS: list[JsonObject] = [
    {"name": "arrivalday", "segment": "arrivalDay={value}", "pattern": r"\d{2}"},
]


def build_contracts(
    tables: list[JsonObject], defaults: JsonObject | None = None
) -> tuple[TableContract, ...]:
    document: JsonObject = {
        "version": 1,
        "deployment": DEPLOYMENT,
        "defaults": {"database": DATABASE, **(defaults or {})},
        "tables": tables,
    }
    config = ConfigLoader().parse(json.dumps(document))

    return ContractBuilder().build(config)


def build_contract(
    table: JsonObject | None = None, defaults: JsonObject | None = None
) -> TableContract:
    (contract,) = build_contracts([{**PARQUET_TABLE, **(table or {})}], defaults)

    return contract


class TestBuiltInDefaults:
    def test_mode_is_active(self) -> None:
        assert build_contract().mode is TableMode.ACTIVE

    def test_timezone_is_utc(self) -> None:
        assert build_contract().timezone == "UTC"

    def test_layout_has_no_partition_keys(self) -> None:
        assert build_contract().layout == PartitionLayout(())

    def test_has_no_partition_index(self) -> None:
        assert build_contract().partition_index_name is None

    def test_evolution_is_the_default_policy(self) -> None:
        assert build_contract().evolution == EvolutionPolicy()

    def test_inspection_uses_the_default_limits(self) -> None:
        assert build_contract().inspection == InspectionLimits()

    def test_removal_grace_is_thirty_minutes(self) -> None:
        assert build_contract().removal_grace == timedelta(seconds=1800)

    def test_reconcile_lookback_is_seventy_two_hours(self) -> None:
        assert build_contract().reconcile_lookback == timedelta(hours=72)

    def test_table_has_no_baseline_and_no_excludes(self) -> None:
        contract = build_contract()

        assert contract.baseline is None
        assert contract.exclude == ()


class TestDefaultsInheritance:
    def test_inherits_database(self) -> None:
        contract = build_contract(defaults={"database": "example_core"})

        assert contract.database == "example_core"

    def test_inherits_mode(self) -> None:
        contract = build_contract(
            table={"database": "example_shadow"}, defaults={"mode": "shadow"}
        )

        assert contract.mode is TableMode.SHADOW

    def test_inherits_timezone(self) -> None:
        contract = build_contract(defaults={"timezone": "America/Chicago"})

        assert contract.timezone == "America/Chicago"

    def test_inherits_partition_keys(self) -> None:
        contract = build_contract(defaults={"partitionKeys": YEAR_AND_MONTH_KEYS})

        assert contract.layout == PartitionLayout((ARRIVAL_YEAR, ARRIVAL_MONTH))

    def test_inherits_partition_index(self) -> None:
        contract = build_contract(
            defaults={"partitionIndex": {"name": "crawler_partition_index"}}
        )

        assert contract.partition_index_name == "crawler_partition_index"

    def test_inherits_evolution(self) -> None:
        contract = build_contract(
            defaults={
                "evolution": {
                    "preset": "strict",
                    "overrides": {"columnMissing": "quarantine"},
                    "bootstrap": True,
                }
            }
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.STRICT,
            overrides={ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE},
            bootstrap=True,
        )

    def test_inherits_inspection(self) -> None:
        contract = build_contract(
            defaults={
                "inspection": {
                    "parquetTailBytes": 1024,
                    "textHeadBytes": 2048,
                    "exactCountMaxBytes": 4096,
                }
            }
        )

        assert contract.inspection == InspectionLimits(1024, 2048, 4096)

    def test_inherits_removal_grace(self) -> None:
        contract = build_contract(defaults={"removalGraceSeconds": 600})

        assert contract.removal_grace == timedelta(seconds=600)

    def test_inherits_reconcile_lookback(self) -> None:
        contract = build_contract(defaults={"reconcile": {"lookbackHours": 24}})

        assert contract.reconcile_lookback == timedelta(hours=24)


class TestTableOverrides:
    def test_database_wins_over_defaults(self) -> None:
        contract = build_contract(table={"database": "example_archive"})

        assert contract.database == "example_archive"

    def test_shadow_mode_wins_over_active_defaults(self) -> None:
        contract = build_contract(
            table={"mode": "shadow", "database": "example_shadow"},
            defaults={"mode": "active"},
        )

        assert contract.mode is TableMode.SHADOW
        assert contract.database == "example_shadow"

    def test_active_mode_wins_over_shadow_defaults(self) -> None:
        contract = build_contract(table={"mode": "active"}, defaults={"mode": "shadow"})

        assert contract.mode is TableMode.ACTIVE

    def test_timezone_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={"timezone": "Europe/Berlin"},
            defaults={"timezone": "America/Chicago"},
        )

        assert contract.timezone == "Europe/Berlin"

    def test_partition_keys_replace_defaults_as_a_whole(self) -> None:
        contract = build_contract(
            table={"partitionKeys": DAY_KEYS},
            defaults={"partitionKeys": YEAR_AND_MONTH_KEYS},
        )

        assert contract.layout == PartitionLayout((ARRIVAL_DAY,))

    def test_empty_partition_keys_remove_the_defaults_keys(self) -> None:
        contract = build_contract(
            table={"partitionKeys": []}, defaults={"partitionKeys": YEAR_AND_MONTH_KEYS}
        )

        assert contract.layout == PartitionLayout(())

    def test_partition_index_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={"partitionIndex": {"name": "inventory_partition_index"}},
            defaults={"partitionIndex": {"name": "crawler_partition_index"}},
        )

        assert contract.partition_index_name == "inventory_partition_index"

    def test_evolution_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "strict", "bootstrap": False}},
            defaults={"evolution": {"preset": "additive", "bootstrap": True}},
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.STRICT, bootstrap=False
        )

    def test_inspection_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={
                "inspection": {
                    "parquetTailBytes": 128,
                    "textHeadBytes": 256,
                    "exactCountMaxBytes": 512,
                }
            },
            defaults={
                "inspection": {
                    "parquetTailBytes": 1024,
                    "textHeadBytes": 2048,
                    "exactCountMaxBytes": 4096,
                }
            },
        )

        assert contract.inspection == InspectionLimits(128, 256, 512)

    def test_removal_grace_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={"removalGraceSeconds": 60}, defaults={"removalGraceSeconds": 600}
        )

        assert contract.removal_grace == timedelta(seconds=60)

    def test_zero_removal_grace_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={"removalGraceSeconds": 0}, defaults={"removalGraceSeconds": 600}
        )

        assert contract.removal_grace == timedelta(0)

    def test_reconcile_wins_over_defaults(self) -> None:
        contract = build_contract(
            table={"reconcile": {"lookbackHours": 6}},
            defaults={"reconcile": {"lookbackHours": 24}},
        )

        assert contract.reconcile_lookback == timedelta(hours=6)


class TestEvolutionMerging:
    def test_takes_preset_from_table_and_bootstrap_from_defaults(self) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "additive"}},
            defaults={"evolution": {"preset": "strict", "bootstrap": True}},
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE, bootstrap=True
        )

    def test_takes_preset_from_defaults_when_table_only_sets_bootstrap(self) -> None:
        contract = build_contract(
            table={"evolution": {"bootstrap": True}},
            defaults={"evolution": {"preset": "strict"}},
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.STRICT, bootstrap=True
        )

    def test_explicit_false_bootstrap_wins_over_true_in_defaults(self) -> None:
        contract = build_contract(
            table={"evolution": {"bootstrap": False}},
            defaults={"evolution": {"bootstrap": True}},
        )

        assert contract.evolution.bootstrap is False

    def test_empty_table_evolution_inherits_everything_from_defaults(self) -> None:
        contract = build_contract(
            table={"evolution": {}},
            defaults={
                "evolution": {
                    "preset": "additive",
                    "overrides": {"typeConflict": "ignore"},
                    "bootstrap": True,
                }
            },
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            overrides={ChangeKind.TYPE_CONFLICT: EvolutionAction.IGNORE},
            bootstrap=True,
        )

    def test_keeps_default_overrides_when_table_sets_only_the_preset(self) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "strict"}},
            defaults={"evolution": {"overrides": {"columnMissing": "quarantine"}}},
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.STRICT,
            overrides={ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE},
        )

    def test_table_overrides_replace_default_overrides_as_a_whole(self) -> None:
        contract = build_contract(
            table={"evolution": {"overrides": {"typeNarrowerInFile": "propose"}}},
            defaults={
                "evolution": {
                    "preset": "additive",
                    "overrides": {"columnMissing": "quarantine"},
                }
            },
        )

        assert contract.evolution.preset is EvolutionPreset.ADDITIVE
        assert dict(contract.evolution.overrides) == {
            ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.PROPOSE
        }
        assert contract.evolution.action(ChangeKind.COLUMN_MISSING) is (
            EvolutionAction.IGNORE
        )

    def test_empty_table_overrides_discard_the_default_overrides(self) -> None:
        contract = build_contract(
            table={"evolution": {"overrides": {}}},
            defaults={"evolution": {"overrides": {"columnMissing": "quarantine"}}},
        )

        assert dict(contract.evolution.overrides) == {}
        assert contract.evolution.action(ChangeKind.COLUMN_MISSING) is (
            EvolutionAction.IGNORE
        )


class TestEvolutionOverrideMapping:
    @pytest.mark.parametrize(
        ("key", "kind", "action_text", "action"),
        [
            ("columnAdded", ChangeKind.COLUMN_ADDED, "apply", EvolutionAction.APPLY),
            (
                "fieldAdded",
                ChangeKind.FIELD_ADDED,
                "quarantine",
                EvolutionAction.QUARANTINE,
            ),
            ("typeWidened", ChangeKind.TYPE_WIDENED, "apply", EvolutionAction.APPLY),
            (
                "typeNarrowerInFile",
                ChangeKind.TYPE_NARROWER_IN_FILE,
                "propose",
                EvolutionAction.PROPOSE,
            ),
            (
                "typeConflict",
                ChangeKind.TYPE_CONFLICT,
                "propose",
                EvolutionAction.PROPOSE,
            ),
            (
                "positionMismatch",
                ChangeKind.POSITION_MISMATCH,
                "ignore",
                EvolutionAction.IGNORE,
            ),
            (
                "columnMissing",
                ChangeKind.COLUMN_MISSING,
                "quarantine",
                EvolutionAction.QUARANTINE,
            ),
            (
                "fieldMissing",
                ChangeKind.FIELD_MISSING,
                "propose",
                EvolutionAction.PROPOSE,
            ),
            (
                "fieldCaseMismatch",
                ChangeKind.FIELD_CASE_MISMATCH,
                "ignore",
                EvolutionAction.IGNORE,
            ),
        ],
    )
    def test_maps_every_camel_case_override_key_to_its_change_kind(
        self, key: str, kind: ChangeKind, action_text: str, action: EvolutionAction
    ) -> None:
        contract = build_contract(
            table={"evolution": {"overrides": {key: action_text}}}
        )

        assert dict(contract.evolution.overrides) == {kind: action}
        assert contract.evolution.action(kind) is action

    @pytest.mark.parametrize(
        ("action_text", "action"),
        [
            ("apply", EvolutionAction.APPLY),
            ("propose", EvolutionAction.PROPOSE),
            ("quarantine", EvolutionAction.QUARANTINE),
            ("ignore", EvolutionAction.IGNORE),
        ],
    )
    def test_maps_every_override_value_to_its_action(
        self, action_text: str, action: EvolutionAction
    ) -> None:
        contract = build_contract(
            table={"evolution": {"overrides": {"typeWidened": action_text}}}
        )

        assert dict(contract.evolution.overrides) == {ChangeKind.TYPE_WIDENED: action}
        assert contract.evolution.action(ChangeKind.TYPE_WIDENED) is action

    def test_maps_several_overrides_at_once(self) -> None:
        contract = build_contract(
            table={
                "evolution": {
                    "overrides": {
                        "columnAdded": "apply",
                        "typeConflict": "propose",
                        "columnMissing": "quarantine",
                    }
                }
            }
        )

        assert dict(contract.evolution.overrides) == {
            ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
            ChangeKind.TYPE_CONFLICT: EvolutionAction.PROPOSE,
            ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE,
        }

    def test_override_wins_over_the_preset_action(self) -> None:
        contract = build_contract(
            table={
                "evolution": {
                    "preset": "additive",
                    "overrides": {"columnAdded": "quarantine"},
                }
            }
        )

        assert contract.evolution.action(ChangeKind.COLUMN_ADDED) is (
            EvolutionAction.QUARANTINE
        )
        assert contract.evolution.action(ChangeKind.FIELD_ADDED) is (
            EvolutionAction.APPLY
        )

    @pytest.mark.parametrize(
        ("preset_text", "preset", "kind", "action"),
        [
            (
                "manual",
                EvolutionPreset.MANUAL,
                ChangeKind.COLUMN_ADDED,
                EvolutionAction.PROPOSE,
            ),
            (
                "additive",
                EvolutionPreset.ADDITIVE,
                ChangeKind.COLUMN_ADDED,
                EvolutionAction.APPLY,
            ),
            (
                "additive",
                EvolutionPreset.ADDITIVE,
                ChangeKind.FIELD_ADDED,
                EvolutionAction.APPLY,
            ),
            (
                "additive",
                EvolutionPreset.ADDITIVE,
                ChangeKind.TYPE_WIDENED,
                EvolutionAction.PROPOSE,
            ),
            (
                "auto",
                EvolutionPreset.AUTO,
                ChangeKind.COLUMN_ADDED,
                EvolutionAction.APPLY,
            ),
            (
                "auto",
                EvolutionPreset.AUTO,
                ChangeKind.FIELD_ADDED,
                EvolutionAction.APPLY,
            ),
            (
                "auto",
                EvolutionPreset.AUTO,
                ChangeKind.TYPE_WIDENED,
                EvolutionAction.APPLY,
            ),
            (
                "strict",
                EvolutionPreset.STRICT,
                ChangeKind.COLUMN_ADDED,
                EvolutionAction.QUARANTINE,
            ),
            (
                "strict",
                EvolutionPreset.STRICT,
                ChangeKind.FIELD_ADDED,
                EvolutionAction.QUARANTINE,
            ),
            (
                "strict",
                EvolutionPreset.STRICT,
                ChangeKind.TYPE_WIDENED,
                EvolutionAction.QUARANTINE,
            ),
        ],
    )
    def test_resolves_presets(
        self,
        preset_text: str,
        preset: EvolutionPreset,
        kind: ChangeKind,
        action: EvolutionAction,
    ) -> None:
        contract = build_contract(table={"evolution": {"preset": preset_text}})

        assert contract.evolution.preset is preset
        assert contract.evolution.action(kind) is action


class TestInspectionAndReconcileMerging:
    def test_merges_inspection_key_by_key(self) -> None:
        contract = build_contract(
            table={"inspection": {"textHeadBytes": 2048}},
            defaults={"inspection": {"parquetTailBytes": 1024}},
        )

        assert contract.inspection == InspectionLimits(
            parquet_tail_bytes=1024,
            text_head_bytes=2048,
            exact_count_max_bytes=InspectionLimits().exact_count_max_bytes,
        )

    def test_table_inspection_key_wins_over_the_same_defaults_key(self) -> None:
        contract = build_contract(
            table={"inspection": {"textHeadBytes": 2048}},
            defaults={
                "inspection": {"textHeadBytes": 4096, "exactCountMaxBytes": 1_000_000}
            },
        )

        assert contract.inspection == InspectionLimits(
            parquet_tail_bytes=InspectionLimits().parquet_tail_bytes,
            text_head_bytes=2048,
            exact_count_max_bytes=1_000_000,
        )

    def test_unset_inspection_keys_fall_back_to_the_built_in_limits(self) -> None:
        contract = build_contract(table={"inspection": {"exactCountMaxBytes": 2048}})

        assert contract.inspection == InspectionLimits(exact_count_max_bytes=2048)

    def test_empty_table_inspection_inherits_the_defaults(self) -> None:
        contract = build_contract(
            table={"inspection": {}},
            defaults={"inspection": {"parquetTailBytes": 1024}},
        )

        assert contract.inspection == InspectionLimits(parquet_tail_bytes=1024)

    def test_empty_table_reconcile_inherits_the_defaults(self) -> None:
        contract = build_contract(
            table={"reconcile": {}}, defaults={"reconcile": {"lookbackHours": 24}}
        )

        assert contract.reconcile_lookback == timedelta(hours=24)


class TestFileFormats:
    @pytest.mark.parametrize(
        ("format_settings", "expected"),
        [
            pytest.param({"type": "parquet"}, ParquetFormat(), id="parquet"),
            pytest.param({"type": "json"}, JsonFormat(), id="json"),
            pytest.param(
                {"type": "json", "compression": "gzip"},
                JsonFormat(Compression.GZIP),
                id="gzipped-json",
            ),
        ],
    )
    def test_maps_parquet_and_json_formats(
        self, format_settings: JsonObject, expected: FileFormat
    ) -> None:
        contract = build_contract(table={"format": format_settings})

        assert contract.file_format == expected

    @pytest.mark.parametrize(
        ("format_settings", "expected"),
        [
            pytest.param({"type": "csv"}, CsvFormat(), id="defaults"),
            pytest.param(
                {"type": "csv", "quoteChar": None}, CsvFormat(), id="null-quote"
            ),
            pytest.param(
                {
                    "type": "csv",
                    "delimiter": "|",
                    "headerLines": 0,
                    "quoteChar": '"',
                    "compression": "gzip",
                },
                CsvFormat("|", 0, '"', Compression.GZIP),
                id="all-options",
            ),
            pytest.param(
                {"type": "csv", "delimiter": "\t", "quoteChar": "'"},
                CsvFormat("\t", 1, "'", Compression.NONE),
                id="tab-with-single-quote",
            ),
        ],
    )
    def test_maps_csv_formats_with_every_option(
        self, format_settings: JsonObject, expected: CsvFormat
    ) -> None:
        contract = build_contract(
            table={"format": format_settings, "columns": RATE_COLUMNS}
        )

        assert contract.file_format == expected


class TestBaselineSchema:
    def test_csv_columns_become_the_baseline(self) -> None:
        contract = build_contract(
            table={"format": {"type": "csv"}, "columns": RATE_COLUMNS}
        )

        assert contract.baseline == RATE_BASELINE
        assert contract.baseline is not None
        assert contract.baseline.names == ("comp_cd", "rate")

    @pytest.mark.parametrize("format_type", ["parquet", "json"])
    def test_baseline_is_absent_when_columns_are_omitted(
        self, format_type: str
    ) -> None:
        contract = build_contract(table={"format": {"type": format_type}})

        assert contract.baseline is None

    @pytest.mark.parametrize("format_type", ["parquet", "json"])
    def test_parquet_and_json_tables_may_have_a_baseline(
        self, format_type: str
    ) -> None:
        contract = build_contract(
            table={"format": {"type": format_type}, "columns": RATE_COLUMNS}
        )

        assert contract.baseline == RATE_BASELINE

    def test_keeps_column_order_and_parses_complex_types(self) -> None:
        contract = build_contract(
            table={
                "columns": [
                    {"name": "id", "type": "bigint"},
                    {"name": "tags", "type": "array<string>"},
                    {"name": "amount", "type": "decimal(10,2)"},
                    {"name": "scores", "type": "struct<sortConfigName:string>"},
                ]
            }
        )

        assert contract.baseline == Schema(
            (
                Column.of("id", "bigint"),
                Column.of("tags", "array<string>"),
                Column.of("amount", "decimal(10,2)"),
                Column.of("scores", "struct<sortConfigName:string>"),
            )
        )

    def test_normalises_column_names_like_the_catalog_does(self) -> None:
        contract = build_contract(
            table={"columns": [{"name": "Rate", "type": "double"}]}
        )

        assert contract.baseline == Schema((Column.of("Rate", "double"),))
        assert contract.baseline is not None
        assert contract.baseline.names == ("rate",)


class TestTableIdentityAndLocation:
    def test_carries_the_deployment_of_the_document(self) -> None:
        assert build_contract().deployment == DEPLOYMENT

    def test_carries_database_name_and_qualified_name(self) -> None:
        contract = build_contract()

        assert contract.database == DATABASE
        assert contract.name == "inventory"
        assert contract.qualified_name == "example_lake.inventory"

    def test_splits_the_location_into_bucket_and_prefix(self) -> None:
        location = build_contract().location

        assert location == S3Location(BUCKET, "lake/inventory/")
        assert location.bucket == BUCKET
        assert location.prefix == "lake/inventory/"

    def test_accepts_a_location_with_a_single_prefix_segment(self) -> None:
        contract = build_contract(table={"location": f"s3://{BUCKET}/inventory/"})

        assert contract.location == S3Location(BUCKET, "inventory/")

    def test_exclude_globs_keep_their_order(self) -> None:
        contract = build_contract(table={"exclude": ["**/*.tmp", "_staging/**"]})

        assert contract.exclude == ("**/*.tmp", "_staging/**")

    def test_exclude_is_an_empty_tuple_when_omitted(self) -> None:
        assert build_contract().exclude == ()

    def test_partition_index_name_comes_from_the_document(self) -> None:
        contract = build_contract(
            defaults={"partitionIndex": {"name": "crawler_partition_index"}}
        )

        assert contract.partition_index_name == "crawler_partition_index"


VALID_BUCKET_NAMES = (
    "abc",
    "b" * 63,
    "example.lake",
    "1.2.3.4.5",
    "xn-example-lake",
    "sthree",
    "example-s3alias-lake",
    "example-mrap",
    "example--x-s3-lake",
)
INTEGRITY_COMBINATIONS = [
    pytest.param(None, None, "etag", id="table-omitted-defaults-omitted"),
    pytest.param(None, "etag", "etag", id="table-omitted-defaults-etag"),
    pytest.param(None, "sha256", "sha256", id="table-omitted-defaults-sha256"),
    pytest.param("etag", None, "etag", id="table-etag-defaults-omitted"),
    pytest.param("etag", "etag", "etag", id="table-etag-defaults-etag"),
    pytest.param("etag", "sha256", "etag", id="table-etag-defaults-sha256"),
    pytest.param("sha256", None, "sha256", id="table-sha256-defaults-omitted"),
    pytest.param("sha256", "etag", "sha256", id="table-sha256-defaults-etag"),
    pytest.param("sha256", "sha256", "sha256", id="table-sha256-defaults-sha256"),
]


def integrity_settings(mode: str | None) -> JsonObject:
    return {} if mode is None else {"integrity": mode}


class TestBucketNames:
    @pytest.mark.parametrize("bucket", VALID_BUCKET_NAMES)
    def test_builds_a_location_in_a_bucket_the_naming_rule_accepts(
        self, bucket: str
    ) -> None:
        contract = build_contract(table={"location": f"s3://{bucket}/lake/inventory/"})

        assert contract.location.bucket == bucket
        assert contract.location == S3Location(bucket, "lake/inventory/")


class TestIntegritySetting:
    @pytest.mark.parametrize(
        ("table_mode", "defaults_mode", "expected"), INTEGRITY_COMBINATIONS
    )
    def test_resolves_from_the_table_else_the_defaults_else_etag(
        self, table_mode: str | None, defaults_mode: str | None, expected: str
    ) -> None:
        contract = build_contract(
            table=integrity_settings(table_mode),
            defaults=integrity_settings(defaults_mode),
        )

        assert contract.integrity == expected

    def test_each_contract_carries_the_integrity_of_its_own_table(self) -> None:
        tables = [
            {**PARQUET_TABLE, "integrity": "etag"},
            {
                **PARQUET_TABLE,
                "name": "customers",
                "location": f"s3://{BUCKET}/lake/customers/",
            },
        ]

        contracts = build_contracts(tables, defaults={"integrity": "sha256"})

        assert [contract.integrity for contract in contracts] == ["etag", "sha256"]


FORMATS_WITH_INTEGRITY: list[JsonObject] = [
    {"format": {"type": "parquet"}},
    {
        "format": {"type": "csv"},
        "columns": [{"name": "sku", "type": "string"}],
    },
    {"format": {"type": "json", "compression": "gzip"}},
]
SHADOW_SETTINGS: JsonObject = {"mode": "shadow", "database": "example_shadow"}


class TestIntegrityIsIndependentOfOtherSettings:
    @pytest.mark.parametrize("integrity", ["etag", "sha256"])
    @pytest.mark.parametrize("preset", ["auto", "additive", "manual", "strict"])
    @pytest.mark.parametrize(
        ("mode_settings", "mode"),
        [
            pytest.param({}, TableMode.ACTIVE, id="active"),
            pytest.param(SHADOW_SETTINGS, TableMode.SHADOW, id="shadow"),
        ],
    )
    def test_keeps_the_integrity_next_to_any_preset_and_mode(
        self,
        integrity: str,
        preset: str,
        mode_settings: JsonObject,
        mode: TableMode,
    ) -> None:
        contract = build_contract(
            table={
                **mode_settings,
                "integrity": integrity,
                "evolution": {"preset": preset},
            }
        )

        assert contract.integrity == integrity
        assert contract.evolution.preset is EvolutionPreset(preset)
        assert contract.mode is mode

    @pytest.mark.parametrize("table", FORMATS_WITH_INTEGRITY)
    def test_changes_nothing_else_in_the_contract(self, table: JsonObject) -> None:
        etag_contract = build_contract(table={**table, "integrity": "etag"})

        sha256_contract = build_contract(table={**table, "integrity": "sha256"})

        assert replace(sha256_contract, integrity=IntegrityMode.ETAG) == etag_contract
        assert sha256_contract != etag_contract


class TestContractCollection:
    def test_builds_one_contract_per_table_in_document_order(self) -> None:
        tables = [
            {**PARQUET_TABLE, "name": "zeta", "location": f"s3://{BUCKET}/lake/zeta/"},
            {
                **PARQUET_TABLE,
                "name": "alpha",
                "location": f"s3://{BUCKET}/lake/alpha/",
            },
            {**PARQUET_TABLE, "name": "mid", "location": f"s3://{BUCKET}/lake/mid/"},
        ]

        contracts = build_contracts(tables)

        assert isinstance(contracts, tuple)
        assert [contract.name for contract in contracts] == ["zeta", "alpha", "mid"]
        assert [contract.location.prefix for contract in contracts] == [
            "lake/zeta/",
            "lake/alpha/",
            "lake/mid/",
        ]

    def test_settings_of_one_table_do_not_leak_into_another(self) -> None:
        tables = [
            {
                **PARQUET_TABLE,
                "name": "first",
                "location": f"s3://{BUCKET}/lake/first/",
                "timezone": "Europe/Berlin",
                "exclude": ["*.tmp"],
            },
            {
                **PARQUET_TABLE,
                "name": "second",
                "location": f"s3://{BUCKET}/lake/second/",
            },
        ]

        first, second = build_contracts(
            tables, defaults={"timezone": "America/Chicago"}
        )

        assert first.timezone == "Europe/Berlin"
        assert first.exclude == ("*.tmp",)
        assert second.timezone == "America/Chicago"
        assert second.exclude == ()

    def test_shadow_table_keeps_its_own_database_next_to_the_active_table(self) -> None:
        tables = [
            PARQUET_TABLE,
            {
                **PARQUET_TABLE,
                "location": f"s3://{BUCKET}/shadow/inventory/",
                "mode": "shadow",
                "database": "example_shadow",
            },
        ]

        active, shadow = build_contracts(tables)

        assert (active.qualified_name, active.mode) == (
            "example_lake.inventory",
            TableMode.ACTIVE,
        )
        assert (shadow.qualified_name, shadow.mode) == (
            "example_shadow.inventory",
            TableMode.SHADOW,
        )
        assert shadow.location == S3Location(BUCKET, "shadow/inventory/")


EXAMPLE_DOCUMENT: JsonObject = {
    "version": 1,
    "deployment": "example-prod",
    "defaults": {
        "database": "example_lake",
        "mode": "active",
        "timezone": "America/Chicago",
        "partitionKeys": [
            {
                "name": "arrivalyear",
                "segment": "arrivalYear={value}",
                "pattern": r"\d{4}",
            },
            {
                "name": "arrivalmonth",
                "segment": "arrivalMonth={value}",
                "pattern": r"\d{2}",
            },
            {
                "name": "arrivalday",
                "segment": "arrivalDay={value}",
                "pattern": r"\d{2}",
            },
            {
                "name": "arrivalhour",
                "segment": "arrivalHour={value}",
                "pattern": r"\d{2}",
            },
        ],
        "partitionIndex": {"name": "crawler_partition_index"},
        "evolution": {"preset": "manual", "overrides": {}, "bootstrap": False},
        "inspection": {
            "parquetTailBytes": 65536,
            "textHeadBytes": 65536,
            "exactCountMaxBytes": 8388608,
        },
        "removalGraceSeconds": 1800,
        "reconcile": {"lookbackHours": 72},
    },
    "tables": [
        {
            "name": "inventory",
            "location": "s3://example-lake/lake/inventory/",
            "format": {"type": "parquet"},
        },
        {
            "name": "rates",
            "location": "s3://example-lake/lake/rates/",
            "format": {
                "type": "csv",
                "delimiter": ",",
                "headerLines": 1,
                "quoteChar": None,
                "compression": "none",
            },
            "columns": [
                {"name": "comp_cd", "type": "string"},
                {"name": "rate", "type": "double"},
            ],
        },
        {
            "name": "customers",
            "location": "s3://example-lake/lake/customers/",
            "format": {"type": "json", "compression": "gzip"},
            "evolution": {"preset": "additive"},
            "exclude": ["**/*.tmp"],
        },
    ],
    "sinks": [
        {"type": "log"},
        {
            "type": "eventbridge",
            "busName": "crawlio-events",
            "filter": {
                "events": [
                    "PartitionAvailable",
                    "SchemaChanged",
                    "SchemaQuarantined",
                ],
                "origins": ["notification", "reconcile"],
                "modes": ["active"],
            },
        },
    ],
}

EXAMPLE_LAYOUT = PartitionLayout(
    (ARRIVAL_YEAR, ARRIVAL_MONTH, ARRIVAL_DAY, ARRIVAL_HOUR)
)


class TestFullExampleDocument:
    @pytest.fixture
    def contracts(self) -> dict[str, TableContract]:
        config = ConfigLoader().parse(json.dumps(EXAMPLE_DOCUMENT))

        return {contract.name: contract for contract in ContractBuilder().build(config)}

    def test_builds_one_contract_per_table_in_document_order(
        self, contracts: dict[str, TableContract]
    ) -> None:
        assert list(contracts) == ["inventory", "rates", "customers"]

    def test_parquet_table_inherits_every_default(
        self, contracts: dict[str, TableContract]
    ) -> None:
        assert contracts["inventory"] == TableContract(
            deployment="example-prod",
            database="example_lake",
            name="inventory",
            location=S3Location("example-lake", "lake/inventory/"),
            layout=EXAMPLE_LAYOUT,
            file_format=ParquetFormat(),
            baseline=None,
            evolution=EvolutionPolicy.from_preset(EvolutionPreset.MANUAL),
            mode=TableMode.ACTIVE,
            timezone="America/Chicago",
            inspection=InspectionLimits(65536, 65536, 8388608),
            removal_grace=timedelta(seconds=1800),
            reconcile_lookback=timedelta(hours=72),
            exclude=(),
            partition_index_name="crawler_partition_index",
        )

    def test_csv_table_inherits_every_default_and_keeps_its_columns(
        self, contracts: dict[str, TableContract]
    ) -> None:
        assert contracts["rates"] == TableContract(
            deployment="example-prod",
            database="example_lake",
            name="rates",
            location=S3Location("example-lake", "lake/rates/"),
            layout=EXAMPLE_LAYOUT,
            file_format=CsvFormat(",", 1, None, Compression.NONE),
            baseline=RATE_BASELINE,
            evolution=EvolutionPolicy.from_preset(EvolutionPreset.MANUAL),
            mode=TableMode.ACTIVE,
            timezone="America/Chicago",
            inspection=InspectionLimits(65536, 65536, 8388608),
            removal_grace=timedelta(seconds=1800),
            reconcile_lookback=timedelta(hours=72),
            exclude=(),
            partition_index_name="crawler_partition_index",
        )

    def test_json_table_overrides_the_preset_and_keeps_its_excludes(
        self, contracts: dict[str, TableContract]
    ) -> None:
        assert contracts["customers"] == TableContract(
            deployment="example-prod",
            database="example_lake",
            name="customers",
            location=S3Location("example-lake", "lake/customers/"),
            layout=EXAMPLE_LAYOUT,
            file_format=JsonFormat(Compression.GZIP),
            baseline=None,
            evolution=EvolutionPolicy.from_preset(
                EvolutionPreset.ADDITIVE, overrides={}, bootstrap=False
            ),
            mode=TableMode.ACTIVE,
            timezone="America/Chicago",
            inspection=InspectionLimits(65536, 65536, 8388608),
            removal_grace=timedelta(seconds=1800),
            reconcile_lookback=timedelta(hours=72),
            exclude=("**/*.tmp",),
            partition_index_name="crawler_partition_index",
        )

    @pytest.mark.parametrize(
        ("name", "mode", "is_lenient_string"),
        [
            ("inventory", ResolutionMode.BY_NAME, False),
            ("rates", ResolutionMode.BY_POSITION, False),
            ("customers", ResolutionMode.BY_NAME, True),
        ],
    )
    def test_comparator_follows_the_file_format(
        self,
        contracts: dict[str, TableContract],
        name: str,
        mode: ResolutionMode,
        is_lenient_string: bool,
    ) -> None:
        comparator = contracts[name].comparator()

        assert comparator.mode is mode
        assert comparator.lenient_string is is_lenient_string


ARCHIVE_DATABASE = "example_archive"
TABLE_DATABASE = "example_table_db"
BUILT_IN_LIMITS = InspectionLimits()
BUILT_IN_EVOLUTION = EvolutionPolicy()
MISSING = object()
CHANGE_KEY_BY_KIND = {
    ChangeKind.COLUMN_ADDED: "columnAdded",
    ChangeKind.FIELD_ADDED: "fieldAdded",
    ChangeKind.TYPE_WIDENED: "typeWidened",
    ChangeKind.TYPE_NARROWER_IN_FILE: "typeNarrowerInFile",
    ChangeKind.TYPE_CONFLICT: "typeConflict",
    ChangeKind.POSITION_MISMATCH: "positionMismatch",
    ChangeKind.COLUMN_MISSING: "columnMissing",
    ChangeKind.FIELD_MISSING: "fieldMissing",
    ChangeKind.FIELD_CASE_MISMATCH: "fieldCaseMismatch",
}
FULL_DEFAULTS: JsonObject = {
    "mode": "active",
    "timezone": "America/Chicago",
    "partitionKeys": YEAR_AND_MONTH_KEYS,
    "partitionIndex": {"name": "crawler_partition_index"},
    "evolution": {
        "preset": "strict",
        "overrides": {"columnMissing": "quarantine"},
        "bootstrap": True,
    },
    "inspection": {
        "parquetTailBytes": 1024,
        "textHeadBytes": 2048,
        "exactCountMaxBytes": 4096,
    },
    "removalGraceSeconds": 600,
    "reconcile": {"lookbackHours": 24},
}
FULL_TABLE_SETTINGS: JsonObject = {
    "database": ARCHIVE_DATABASE,
    "mode": "shadow",
    "timezone": "Europe/Berlin",
    "partitionKeys": DAY_KEYS,
    "partitionIndex": {"name": "inventory_partition_index"},
    "evolution": {
        "preset": "additive",
        "overrides": {"typeNarrowerInFile": "propose"},
        "bootstrap": False,
    },
    "inspection": {
        "parquetTailBytes": 128,
        "textHeadBytes": 256,
        "exactCountMaxBytes": 512,
    },
    "removalGraceSeconds": 60,
    "reconcile": {"lookbackHours": 6},
}


def lookup(settings: JsonObject, path: tuple[str, ...]) -> object:
    written: object = settings
    for key in path:
        if not isinstance(written, dict) or key not in written:
            return MISSING
        written = written[key]

    return written


@dataclass(frozen=True, slots=True)
class Layers:
    table: JsonObject
    defaults: JsonObject

    def effective(self, *path: str, built_in: object) -> object:
        for settings_layer in (self.table, self.defaults):
            written = lookup(settings_layer, path)
            if written is not MISSING:
                return written

        return built_in

    def settings(self) -> JsonObject:
        return {
            "database": self.effective("database", built_in=DATABASE),
            "mode": self.effective("mode", built_in="active"),
            "timezone": self.effective("timezone", built_in="UTC"),
            "partitionKeys": self.effective("partitionKeys", built_in=[]),
            "partitionIndex": self.effective("partitionIndex", "name", built_in=None),
            "evolution": self.evolution(),
            "inspection": self.inspection(),
            "removalGraceSeconds": self.effective("removalGraceSeconds", built_in=1800),
            "reconcile": {
                "lookbackHours": self.effective(
                    "reconcile", "lookbackHours", built_in=72
                )
            },
            "integrity": self.effective("integrity", built_in="etag"),
        }

    def evolution(self) -> JsonObject:
        return {
            "preset": self.effective(
                "evolution", "preset", built_in=BUILT_IN_EVOLUTION.preset.value
            ),
            "overrides": self.effective(
                "evolution",
                "overrides",
                built_in={
                    CHANGE_KEY_BY_KIND[kind]: action.value
                    for kind, action in BUILT_IN_EVOLUTION.overrides.items()
                },
            ),
            "bootstrap": self.effective(
                "evolution", "bootstrap", built_in=BUILT_IN_EVOLUTION.bootstrap
            ),
        }

    def inspection(self) -> JsonObject:
        return {
            "parquetTailBytes": self.effective(
                "inspection",
                "parquetTailBytes",
                built_in=BUILT_IN_LIMITS.parquet_tail_bytes,
            ),
            "textHeadBytes": self.effective(
                "inspection",
                "textHeadBytes",
                built_in=BUILT_IN_LIMITS.text_head_bytes,
            ),
            "exactCountMaxBytes": self.effective(
                "inspection",
                "exactCountMaxBytes",
                built_in=BUILT_IN_LIMITS.exact_count_max_bytes,
            ),
        }


def written_settings(contract: TableContract) -> JsonObject:
    return {
        "database": contract.database,
        "mode": contract.mode.value,
        "timezone": contract.timezone,
        "partitionKeys": [
            {"name": key.name, "segment": key.segment, "pattern": key.pattern}
            for key in contract.layout.keys
        ],
        "partitionIndex": contract.partition_index_name,
        "evolution": {
            "preset": contract.evolution.preset.value,
            "overrides": {
                CHANGE_KEY_BY_KIND[kind]: action.value
                for kind, action in contract.evolution.overrides.items()
            },
            "bootstrap": contract.evolution.bootstrap,
        },
        "inspection": {
            "parquetTailBytes": contract.inspection.parquet_tail_bytes,
            "textHeadBytes": contract.inspection.text_head_bytes,
            "exactCountMaxBytes": contract.inspection.exact_count_max_bytes,
        },
        "removalGraceSeconds": contract.removal_grace // timedelta(seconds=1),
        "reconcile": {
            "lookbackHours": contract.reconcile_lookback // timedelta(hours=1)
        },
        "integrity": contract.integrity.value,
    }


def optional_object(
    **members: st.SearchStrategy[object],
) -> st.SearchStrategy[JsonObject]:
    return st.fixed_dictionaries({}, optional=members)


def settings_members(
    timezones: list[str],
    key_lists: list[list[JsonObject]],
    partition_index_name: str,
    override_maps: list[JsonObject],
    sizes: st.SearchStrategy[int],
    lookbacks: st.SearchStrategy[int],
) -> dict[str, st.SearchStrategy[object]]:
    return {
        "mode": st.sampled_from(["active", "shadow"]),
        "timezone": st.sampled_from(timezones),
        "partitionKeys": st.sampled_from(key_lists),
        "partitionIndex": st.just({"name": partition_index_name}),
        "evolution": optional_object(
            preset=st.sampled_from(["auto", "additive", "manual", "strict"]),
            overrides=st.sampled_from(override_maps),
            bootstrap=st.booleans(),
        ),
        "inspection": optional_object(
            parquetTailBytes=sizes, textHeadBytes=sizes, exactCountMaxBytes=sizes
        ),
        "removalGraceSeconds": sizes | st.just(0),
        "reconcile": optional_object(lookbackHours=lookbacks),
        "integrity": st.sampled_from(["etag", "sha256"]),
    }


TABLE_SETTINGS = optional_object(
    database=st.just(TABLE_DATABASE),
    **settings_members(
        ["Europe/Berlin", "Asia/Tokyo"],
        [[], DAY_KEYS],
        "inventory_partition_index",
        [{}, {"typeNarrowerInFile": "propose"}],
        st.integers(8, 1000),
        st.integers(8, 1000),
    ),
)
DEFAULTS_SETTINGS = optional_object(
    **settings_members(
        ["America/Chicago", "Australia/Sydney"],
        [[], YEAR_AND_MONTH_KEYS],
        "crawler_partition_index",
        [
            {},
            {"columnMissing": "quarantine"},
            {"typeConflict": "ignore", "fieldMissing": "propose"},
        ],
        st.integers(1001, 100000),
        st.integers(1001, 1056),
    ),
)


def with_database_for_shadow_mode(
    table: JsonObject, defaults: JsonObject
) -> JsonObject:
    if Layers(table, defaults).effective("mode", built_in="active") != "shadow":
        return table

    return {**table, "database": TABLE_DATABASE}


class TestLayeredSettings:
    @settings(max_examples=300)
    @given(TABLE_SETTINGS, DEFAULTS_SETTINGS)
    def test_every_setting_comes_from_the_table_else_the_defaults_else_the_built_in(
        self, table_settings: JsonObject, defaults_settings: JsonObject
    ) -> None:
        table = with_database_for_shadow_mode(table_settings, defaults_settings)

        contract = build_contract(table=table, defaults=defaults_settings)

        assert written_settings(contract) == Layers(table, defaults_settings).settings()

    def test_table_settings_apply_when_the_defaults_set_nothing(self) -> None:
        contract = build_contract(table=FULL_TABLE_SETTINGS)

        assert contract == TableContract(
            deployment=DEPLOYMENT,
            database=ARCHIVE_DATABASE,
            name="inventory",
            location=S3Location(BUCKET, "lake/inventory/"),
            layout=PartitionLayout((ARRIVAL_DAY,)),
            file_format=ParquetFormat(),
            baseline=None,
            evolution=EvolutionPolicy.from_preset(
                EvolutionPreset.ADDITIVE,
                overrides={ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.PROPOSE},
                bootstrap=False,
            ),
            mode=TableMode.SHADOW,
            timezone="Europe/Berlin",
            inspection=InspectionLimits(128, 256, 512),
            removal_grace=timedelta(seconds=60),
            reconcile_lookback=timedelta(hours=6),
            exclude=(),
            partition_index_name="inventory_partition_index",
        )

    def test_defaults_settings_apply_when_the_table_sets_nothing(self) -> None:
        contract = build_contract(defaults=FULL_DEFAULTS)

        assert contract == TableContract(
            deployment=DEPLOYMENT,
            database=DATABASE,
            name="inventory",
            location=S3Location(BUCKET, "lake/inventory/"),
            layout=PartitionLayout((ARRIVAL_YEAR, ARRIVAL_MONTH)),
            file_format=ParquetFormat(),
            baseline=None,
            evolution=EvolutionPolicy.from_preset(
                EvolutionPreset.STRICT,
                overrides={ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE},
                bootstrap=True,
            ),
            mode=TableMode.ACTIVE,
            timezone="America/Chicago",
            inspection=InspectionLimits(1024, 2048, 4096),
            removal_grace=timedelta(seconds=600),
            reconcile_lookback=timedelta(hours=24),
            exclude=(),
            partition_index_name="crawler_partition_index",
        )

    def test_zero_removal_grace_in_the_defaults_is_inherited(self) -> None:
        contract = build_contract(defaults={"removalGraceSeconds": 0})

        assert contract.removal_grace == timedelta(0)

    def test_table_without_partition_keys_inherits_empty_defaults_keys_as_none(
        self,
    ) -> None:
        contract = build_contract(defaults={"partitionKeys": []})

        assert contract.layout == PartitionLayout(())


class TestInspectionLimitsAcrossLevels:
    def test_each_limit_comes_from_its_own_level(self) -> None:
        contract = build_contract(
            table={"inspection": {"parquetTailBytes": 128}},
            defaults={"inspection": {"textHeadBytes": 2048}},
        )

        assert contract.inspection == InspectionLimits(
            parquet_tail_bytes=128,
            text_head_bytes=2048,
            exact_count_max_bytes=BUILT_IN_LIMITS.exact_count_max_bytes,
        )

    def test_limits_set_at_both_levels_take_the_table_value(self) -> None:
        contract = build_contract(
            table={"inspection": {"parquetTailBytes": 128, "exactCountMaxBytes": 512}},
            defaults={
                "inspection": {"textHeadBytes": 2048, "exactCountMaxBytes": 4096}
            },
        )

        assert contract.inspection == InspectionLimits(128, 2048, 512)

    def test_table_reconcile_applies_without_defaults(self) -> None:
        contract = build_contract(table={"reconcile": {"lookbackHours": 6}})

        assert contract.reconcile_lookback == timedelta(hours=6)


class TestEvolutionAcrossLevels:
    def test_default_overrides_still_beat_the_table_preset(self) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "strict"}},
            defaults={"evolution": {"overrides": {"columnAdded": "apply"}}},
        )

        assert contract.evolution.preset is EvolutionPreset.STRICT
        assert contract.evolution.action(ChangeKind.COLUMN_ADDED) is (
            EvolutionAction.APPLY
        )
        assert contract.evolution.action(ChangeKind.FIELD_ADDED) is (
            EvolutionAction.QUARANTINE
        )

    def test_table_overrides_without_a_preset_use_the_default_preset(self) -> None:
        contract = build_contract(
            table={"evolution": {"overrides": {"columnMissing": "propose"}}},
            defaults={"evolution": {"preset": "additive", "bootstrap": True}},
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            overrides={ChangeKind.COLUMN_MISSING: EvolutionAction.PROPOSE},
            bootstrap=True,
        )

    def test_true_default_bootstrap_applies_next_to_a_table_preset(self) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "strict"}},
            defaults={"evolution": {"bootstrap": True}},
        )

        assert contract.evolution.preset is EvolutionPreset.STRICT
        assert contract.evolution.bootstrap is True

    def test_preset_falls_back_to_the_built_in_one_when_only_bootstrap_is_set(
        self,
    ) -> None:
        contract = build_contract(
            table={"evolution": {"bootstrap": True}},
            defaults={"evolution": {"overrides": {"columnMissing": "propose"}}},
        )

        assert contract.evolution.preset is EvolutionPolicy().preset

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_every_preset_maps_to_its_own_policy(self, preset: EvolutionPreset) -> None:
        contract = build_contract(table={"evolution": {"preset": preset.value}})

        assert contract.evolution == EvolutionPolicy.from_preset(preset)


WIDENED_QUANTITY = SchemaChange(
    ChangeKind.TYPE_WIDENED, "quantity", PrimitiveType("int"), PrimitiveType("bigint")
)
ATHENA_AND_SPARK_4 = ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4))
NAMED_READERS = [reader for reader in Reader if reader is not Reader.UNKNOWN]
reader_lists = st.lists(st.sampled_from(NAMED_READERS), min_size=1, unique=True).map(
    lambda readers: [reader.value for reader in readers]
) | st.just(["unknown"])
READER_SETTINGS = optional_object(compatibility=optional_object(readers=reader_lists))


def compatibility_of(*readers: str) -> JsonObject:
    return {"compatibility": {"readers": list(readers)}}


def reader_set_of(names: object) -> ReaderSet:
    assert isinstance(names, list)

    return ReaderSet(tuple(Reader(str(name)) for name in names))


class TestReaderMapping:
    def test_readers_are_unknown_when_no_level_sets_them(self) -> None:
        contract = build_contract()

        assert contract.evolution.readers == ReaderSet.unknown()

    def test_readers_are_unknown_when_compatibility_is_empty_at_both_levels(
        self,
    ) -> None:
        contract = build_contract(
            table={"compatibility": {}}, defaults={"compatibility": {}}
        )

        assert contract.evolution.readers == ReaderSet.unknown()

    @pytest.mark.parametrize("reader", list(Reader))
    def test_maps_each_reader_on_a_table(self, reader: Reader) -> None:
        contract = build_contract(table=compatibility_of(reader.value))

        assert contract.evolution.readers == ReaderSet((reader,))

    @pytest.mark.parametrize("reader", list(Reader))
    def test_maps_each_reader_from_the_defaults(self, reader: Reader) -> None:
        contract = build_contract(defaults=compatibility_of(reader.value))

        assert contract.evolution.readers == ReaderSet((reader,))

    def test_maps_every_named_reader_together(self) -> None:
        contract = build_contract(
            table=compatibility_of(*(reader.value for reader in NAMED_READERS))
        )

        assert contract.evolution.readers == ReaderSet(tuple(NAMED_READERS))

    def test_the_order_the_readers_are_written_in_does_not_matter(self) -> None:
        forwards = build_contract(table=compatibility_of("athena-v3", "spark-4"))
        backwards = build_contract(table=compatibility_of("spark-4", "athena-v3"))

        assert forwards == backwards
        assert forwards.evolution.readers == ATHENA_AND_SPARK_4

    def test_a_table_inherits_the_default_readers(self) -> None:
        contract = build_contract(defaults=compatibility_of("athena-v3", "spark-3.5"))

        assert contract.evolution.readers == ReaderSet(
            (Reader.ATHENA_V3, Reader.SPARK_3_5)
        )

    def test_table_readers_replace_the_default_readers_instead_of_merging(
        self,
    ) -> None:
        contract = build_contract(
            table=compatibility_of("spark-4"),
            defaults=compatibility_of("athena-v3", "hive-3"),
        )

        assert contract.evolution.readers == ReaderSet((Reader.SPARK_4,))

    def test_an_empty_table_compatibility_inherits_the_default_readers(self) -> None:
        contract = build_contract(
            table={"compatibility": {}}, defaults=compatibility_of("athena-v3")
        )

        assert contract.evolution.readers == ReaderSet((Reader.ATHENA_V3,))

    def test_table_unknown_replaces_named_default_readers(self) -> None:
        contract = build_contract(
            table=compatibility_of("unknown"),
            defaults=compatibility_of("athena-v3", "spark-4"),
        )

        assert contract.evolution.readers == ReaderSet.unknown()

    def test_table_named_readers_replace_unknown_default_readers(self) -> None:
        contract = build_contract(
            table=compatibility_of("hive-3"), defaults=compatibility_of("unknown")
        )

        assert contract.evolution.readers == ReaderSet((Reader.HIVE_3,))

    def test_readers_of_one_table_do_not_reach_another(self) -> None:
        contracts = build_contracts(
            [
                {**PARQUET_TABLE, **compatibility_of("spark-4")},
                {
                    **PARQUET_TABLE,
                    "name": "customers",
                    "location": f"s3://{BUCKET}/lake/customers/",
                },
            ],
            compatibility_of("athena-v3"),
        )

        assert [contract.evolution.readers for contract in contracts] == [
            ReaderSet((Reader.SPARK_4,)),
            ReaderSet((Reader.ATHENA_V3,)),
        ]

    def test_readers_combine_with_the_preset_overrides_and_bootstrap_of_other_levels(
        self,
    ) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "strict"}, **compatibility_of("spark-4")},
            defaults={
                "evolution": {
                    "overrides": {"columnMissing": "quarantine"},
                    "bootstrap": True,
                },
                **compatibility_of("athena-v3"),
            },
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.STRICT,
            overrides={ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE},
            bootstrap=True,
            readers=ReaderSet((Reader.SPARK_4,)),
        )

    def test_default_readers_combine_with_a_table_preset(self) -> None:
        contract = build_contract(
            table={"evolution": {"preset": "additive"}},
            defaults=compatibility_of("spark-3.5", "hive-3"),
        )

        assert contract.evolution == EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            readers=ReaderSet((Reader.SPARK_3_5, Reader.HIVE_3)),
        )

    @pytest.mark.parametrize(
        ("readers", "action"),
        [
            pytest.param(None, EvolutionAction.PROPOSE, id="omitted"),
            pytest.param(["unknown"], EvolutionAction.PROPOSE, id="unknown"),
            pytest.param(["spark-3.5"], EvolutionAction.PROPOSE, id="spark-3.5"),
            pytest.param(["hive-3"], EvolutionAction.PROPOSE, id="hive-3"),
            pytest.param(["athena-v3"], EvolutionAction.APPLY, id="athena-v3"),
            pytest.param(
                ["athena-v3", "spark-4"], EvolutionAction.APPLY, id="athena-v3-spark-4"
            ),
            pytest.param(
                ["athena-v3", "spark-3.5"], EvolutionAction.PROPOSE, id="mixed-unsafe"
            ),
        ],
    )
    def test_configured_readers_decide_whether_a_parquet_widening_applies(
        self, readers: list[str] | None, action: EvolutionAction
    ) -> None:
        table = {} if readers is None else compatibility_of(*readers)
        contract = build_contract(table=table)

        resolved = contract.evolution.resolve(WIDENED_QUANTITY, contract.file_format)

        assert resolved.effective is action


class TestReadersAcrossLevels:
    @settings(max_examples=200)
    @given(READER_SETTINGS, READER_SETTINGS)
    def test_readers_come_from_the_table_else_the_defaults_else_unknown(
        self, table_settings: JsonObject, defaults_settings: JsonObject
    ) -> None:
        contract = build_contract(table=table_settings, defaults=defaults_settings)

        effective = Layers(table_settings, defaults_settings).effective(
            "compatibility", "readers", built_in=["unknown"]
        )

        assert contract.evolution.readers == reader_set_of(effective)


class TestPartitionKeyMapping:
    def test_key_without_a_pattern_maps_to_a_key_without_a_pattern(self) -> None:
        contract = build_contract(
            table={"partitionKeys": [{"name": "dt", "segment": "dt={value}"}]}
        )

        assert contract.layout == PartitionLayout((PartitionKey("dt", "dt={value}"),))
        assert contract.layout.keys[0].pattern is None

    def test_keys_with_and_without_patterns_keep_their_order(self) -> None:
        contract = build_contract(
            table={
                "partitionKeys": [
                    {"name": "region", "segment": "region={value}"},
                    {"name": "dt", "segment": "dt={value}", "pattern": r"\d{8}"},
                    {"name": "shard", "segment": "s_{value}_x"},
                ]
            }
        )

        assert contract.layout == PartitionLayout(
            (
                PartitionKey("region", "region={value}", None),
                PartitionKey("dt", "dt={value}", r"\d{8}"),
                PartitionKey("shard", "s_{value}_x", None),
            )
        )

    def test_inherited_keys_without_patterns_map_the_same_way(self) -> None:
        contract = build_contract(
            defaults={"partitionKeys": [{"name": "dt", "segment": "dt={value}"}]}
        )

        assert contract.layout == PartitionLayout((PartitionKey("dt", "dt={value}"),))

    def test_layout_applies_the_documented_segments_and_patterns(self) -> None:
        layout = build_contract(defaults={"partitionKeys": YEAR_AND_MONTH_KEYS}).layout

        path = layout.parse("arrivalYear=2026/arrivalMonth=10/part-0.parquet")

        assert path.values == ("2026", "10")
        assert path.as_dict(layout) == {"arrivalyear": "2026", "arrivalmonth": "10"}
        with pytest.raises(LayoutMismatch):
            layout.parse("arrivalYear=26/arrivalMonth=10/part-0.parquet")

    def test_layout_without_patterns_accepts_any_value(self) -> None:
        layout = build_contract(
            table={"partitionKeys": [{"name": "region", "segment": "region={value}"}]}
        ).layout

        assert layout.parse("region=us-east/part-0.parquet").values == ("us-east",)


class TestFormatOptionDefaults:
    def test_csv_options_default_to_comma_one_header_line_no_quote_no_compression(
        self,
    ) -> None:
        contract = build_contract(
            table={"format": {"type": "csv"}, "columns": RATE_COLUMNS}
        )

        assert isinstance(contract.file_format, CsvFormat)
        assert contract.file_format.delimiter == ","
        assert contract.file_format.header_lines == 1
        assert contract.file_format.quote_char is None
        assert contract.file_format.compression is Compression.NONE

    @pytest.mark.parametrize(
        ("option", "value", "expected"),
        [
            pytest.param("delimiter", ";", CsvFormat(delimiter=";"), id="delimiter"),
            pytest.param("headerLines", 0, CsvFormat(header_lines=0), id="headers"),
            pytest.param("quoteChar", '"', CsvFormat(quote_char='"'), id="quote"),
            pytest.param(
                "compression",
                "gzip",
                CsvFormat(compression=Compression.GZIP),
                id="compression",
            ),
        ],
    )
    def test_a_single_csv_option_leaves_the_others_at_their_defaults(
        self, option: str, value: object, expected: CsvFormat
    ) -> None:
        contract = build_contract(
            table={"format": {"type": "csv", option: value}, "columns": RATE_COLUMNS}
        )

        assert contract.file_format == expected

    def test_json_compression_defaults_to_none(self) -> None:
        contract = build_contract(table={"format": {"type": "json"}})

        assert isinstance(contract.file_format, JsonFormat)
        assert contract.file_format.compression is Compression.NONE


class TestBuiltContractBehaviour:
    @pytest.mark.parametrize(
        ("uri", "bucket", "prefix"),
        [
            pytest.param(f"s3://{BUCKET}/a/", BUCKET, "a/", id="single-segment"),
            pytest.param(f"s3://{BUCKET}/a/b/c/", BUCKET, "a/b/c/", id="nested"),
            pytest.param(
                "s3://example.lake.bucket/raw/",
                "example.lake.bucket",
                "raw/",
                id="dotted-bucket",
            ),
            pytest.param(
                f"s3://{BUCKET}/year=2026/inventory_v1.0/",
                BUCKET,
                "year=2026/inventory_v1.0/",
                id="punctuation",
            ),
            pytest.param(f"s3://{BUCKET}/", BUCKET, "", id="bucket-root"),
            pytest.param("s3://abc/", "abc", "", id="short-bucket-root"),
            pytest.param(f"s3://{BUCKET}/la\nke/", BUCKET, "la\nke/", id="line-feed"),
            pytest.param(f"s3://{BUCKET}/\nlake/", BUCKET, "\nlake/", id="leading-lf"),
            pytest.param(f"s3://{BUCKET}/lake\n/", BUCKET, "lake\n/", id="trailing-lf"),
            pytest.param(f"s3://{BUCKET}/la\rke/", BUCKET, "la\rke/", id="carriage"),
            pytest.param(
                f"s3://{BUCKET}/a/b\nc/d/", BUCKET, "a/b\nc/d/", id="nested-line-feed"
            ),
        ],
    )
    def test_location_is_split_into_bucket_and_prefix(
        self, uri: str, bucket: str, prefix: str
    ) -> None:
        contract = build_contract(table={"location": uri})

        assert contract.location == S3Location(bucket, prefix)
        assert contract.location.uri == uri

    def test_bucket_root_location_covers_every_key_of_the_bucket(self) -> None:
        contract = build_contract(table={"location": f"s3://{BUCKET}/"})

        assert contract.contains(BUCKET, "part-0.parquet")
        assert contract.contains(BUCKET, "lake/inventory/part-0.parquet")
        assert not contract.contains("other-lake", "part-0.parquet")

    def test_bucket_root_location_resolves_keys_through_a_registry(self) -> None:
        contract = build_contract(table={"location": f"s3://{BUCKET}/"})

        resolution = ContractRegistry((contract,)).resolve(BUCKET, "part-0.parquet")

        assert isinstance(resolution, LocatedObject)
        assert resolution.contract == contract
        assert resolution.relative == "part-0.parquet"

    @pytest.mark.parametrize("prefix", ["la\nke/", "\nlake/", "lake\n/", "la\rke/"])
    def test_line_break_location_resolves_keys_through_a_registry(
        self, prefix: str
    ) -> None:
        contract = build_contract(table={"location": f"s3://{BUCKET}/{prefix}"})

        resolution = ContractRegistry((contract,)).resolve(
            BUCKET, f"{prefix}part-0.parquet"
        )

        assert isinstance(resolution, LocatedObject)
        assert resolution.contract == contract
        assert resolution.relative == "part-0.parquet"

    def test_partition_index_name_is_kept_as_written(self) -> None:
        contract = build_contract(defaults={"partitionIndex": {"name": "My Index.v2"}})

        assert contract.partition_index_name == "My Index.v2"

    def test_location_covers_its_own_keys_only(self) -> None:
        contract = build_contract()

        assert contract.contains(BUCKET, "lake/inventory/part-0.parquet")
        assert not contract.contains(BUCKET, "lake/inventory-old/part-0.parquet")
        assert not contract.contains("other-lake", "lake/inventory/part-0.parquet")

    def test_exclude_globs_match_relative_keys(self) -> None:
        contract = build_contract(table={"exclude": ["**/*.tmp", "_staging/**"]})

        assert contract.excludes("a.tmp")
        assert contract.excludes("x=1/b/a.tmp")
        assert contract.excludes("_staging/x/y")
        assert not contract.excludes("x=1/a.parquet")

    def test_empty_exclude_list_builds_an_empty_tuple(self) -> None:
        contract = build_contract(table={"exclude": []})

        assert contract.exclude == ()
        assert not contract.excludes("a.tmp")

    def test_qualified_name_uses_the_database_of_the_table(self) -> None:
        contract = build_contract(table={"database": ARCHIVE_DATABASE})

        assert contract.database == ARCHIVE_DATABASE
        assert contract.qualified_name == "example_archive.inventory"

    def test_csv_column_may_reuse_a_defaults_key_name_when_the_table_has_no_keys(
        self,
    ) -> None:
        contract = build_contract(
            table={
                "format": {"type": "csv"},
                "columns": [{"name": "arrivalyear", "type": "string"}],
                "partitionKeys": [],
            },
            defaults={"partitionKeys": YEAR_AND_MONTH_KEYS},
        )

        assert contract.layout == PartitionLayout(())
        assert contract.baseline == Schema((Column.of("arrivalyear", "string"),))

    def test_csv_table_inherits_partition_keys_next_to_its_columns(self) -> None:
        contract = build_contract(
            table={"format": {"type": "csv"}, "columns": RATE_COLUMNS},
            defaults={"partitionKeys": YEAR_AND_MONTH_KEYS},
        )

        assert contract.layout == PartitionLayout((ARRIVAL_YEAR, ARRIVAL_MONTH))
        assert contract.baseline == RATE_BASELINE


class TestRepeatableBuilds:
    def test_building_twice_from_the_same_config_gives_equal_contracts(self) -> None:
        config = ConfigLoader().parse(json.dumps(EXAMPLE_DOCUMENT))
        builder = ContractBuilder()

        first = builder.build(config)
        second = builder.build(config)

        assert isinstance(first, tuple)
        assert isinstance(second, tuple)
        assert first == second

    def test_independent_parses_of_the_same_text_give_equal_contracts(self) -> None:
        text = json.dumps(EXAMPLE_DOCUMENT)

        first = ContractBuilder().build(ConfigLoader().parse(text))
        second = ContractBuilder().build(ConfigLoader().parse(text))

        assert first == second

    def test_building_leaves_the_config_unchanged(self) -> None:
        config = ConfigLoader().parse(json.dumps(EXAMPLE_DOCUMENT))
        before = config.model_dump()

        ContractBuilder().build(config)

        assert config.model_dump() == before
        assert config == ConfigLoader().parse(json.dumps(EXAMPLE_DOCUMENT))


class TestTablesAcrossDatabases:
    @pytest.fixture
    def contracts(self) -> tuple[TableContract, ...]:
        return build_contracts(
            [
                PARQUET_TABLE,
                {
                    **PARQUET_TABLE,
                    "database": ARCHIVE_DATABASE,
                    "location": f"s3://{BUCKET}/archive/inventory/",
                },
                {
                    **PARQUET_TABLE,
                    "name": "customers",
                    "database": ARCHIVE_DATABASE,
                    "location": f"s3://{BUCKET}/archive/customers/",
                },
                {
                    **PARQUET_TABLE,
                    "name": "customers",
                    "location": f"s3://{BUCKET}/lake/customers/",
                },
            ]
        )

    def test_each_table_uses_its_own_database_in_document_order(
        self, contracts: tuple[TableContract, ...]
    ) -> None:
        assert [contract.qualified_name for contract in contracts] == [
            "example_lake.inventory",
            "example_archive.inventory",
            "example_archive.customers",
            "example_lake.customers",
        ]

    def test_every_contract_carries_the_deployment(
        self, contracts: tuple[TableContract, ...]
    ) -> None:
        assert {contract.deployment for contract in contracts} == {DEPLOYMENT}

    def test_tables_that_set_nothing_share_the_inherited_settings(self) -> None:
        first, second = build_contracts(
            [
                {**PARQUET_TABLE, "name": "first", "location": f"s3://{BUCKET}/a/"},
                {**PARQUET_TABLE, "name": "second", "location": f"s3://{BUCKET}/b/"},
            ],
            defaults=FULL_DEFAULTS,
        )

        assert written_settings(first) == written_settings(second)

    def test_nested_settings_of_one_table_do_not_leak_into_the_next(self) -> None:
        first_table: JsonObject = {
            **PARQUET_TABLE,
            "name": "first",
            "location": f"s3://{BUCKET}/lake/first/",
            "evolution": {
                "preset": "additive",
                "overrides": {"typeConflict": "ignore"},
                "bootstrap": False,
            },
            "inspection": {"textHeadBytes": 7},
            "reconcile": {"lookbackHours": 1},
            "partitionKeys": DAY_KEYS,
        }
        second_table: JsonObject = {
            **PARQUET_TABLE,
            "name": "second",
            "location": f"s3://{BUCKET}/lake/second/",
        }

        _, second = build_contracts([first_table, second_table], FULL_DEFAULTS)
        (alone,) = build_contracts([second_table], FULL_DEFAULTS)

        assert second == alone


class TestMinimumExactCountLimit:
    def test_minimum_exact_count_limit_in_the_table_builds(self) -> None:
        contract = build_contract(table={"inspection": {"exactCountMaxBytes": 1}})

        assert contract.inspection == InspectionLimits(exact_count_max_bytes=1)

    def test_minimum_exact_count_limit_in_the_defaults_is_inherited(self) -> None:
        contract = build_contract(defaults={"inspection": {"exactCountMaxBytes": 1}})

        assert contract.inspection == InspectionLimits(exact_count_max_bytes=1)

    def test_minimum_exact_count_limit_is_not_replaced_by_the_built_in_limit(
        self,
    ) -> None:
        contract = build_contract(
            table={"inspection": {"exactCountMaxBytes": 1}},
            defaults={"inspection": {"exactCountMaxBytes": 4096}},
        )

        assert contract.inspection.exact_count_max_bytes == 1

    def test_integral_float_limits_build_the_same_contract_as_integers(self) -> None:
        written_as_float = build_contract(
            table={"inspection": {"exactCountMaxBytes": 1.0, "textHeadBytes": 2e3}}
        )

        written_as_integer = build_contract(
            table={"inspection": {"exactCountMaxBytes": 1, "textHeadBytes": 2000}}
        )

        assert written_as_float == written_as_integer

    def test_every_limit_at_its_minimum_builds(self) -> None:
        contract = build_contract(
            table={
                "inspection": {
                    "parquetTailBytes": 8,
                    "textHeadBytes": 1,
                    "exactCountMaxBytes": 1,
                }
            }
        )

        assert contract.inspection == InspectionLimits(
            parquet_tail_bytes=8, text_head_bytes=1, exact_count_max_bytes=1
        )


class TestWhitespaceColumnNames:
    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("\u00a0", id="no-break-space"),
            pytest.param("\u3000", id="ideographic-space"),
            pytest.param("\u00a0\u3000", id="mixed-non-ascii"),
            pytest.param("\x85", id="next-line"),
            pytest.param(" \u2003\t", id="mixed-ascii-and-non-ascii"),
        ],
    )
    def test_rejects_a_column_named_with_whitespace_only(self, name: str) -> None:
        with pytest.raises(ConfigError) as raised:
            build_contract(table={"columns": [{"name": name, "type": "string"}]})

        assert [problem.path for problem in raised.value.problems] == [
            "tables[0].columns[0].name"
        ]

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("\u00a0id\u3000", id="non-ascii-padding"),
            pytest.param("\u2003ID\x85", id="non-ascii-padding-and-case"),
            pytest.param(" \tId\n", id="ascii-padding-and-case"),
        ],
    )
    def test_builds_a_column_named_without_its_surrounding_whitespace(
        self, name: str
    ) -> None:
        contract = build_contract(table={"columns": [{"name": name, "type": "bigint"}]})

        assert contract.baseline == Schema((Column.of("id", "bigint"),))
        assert contract.baseline is not None
        assert contract.baseline.names == ("id",)

    def test_keeps_whitespace_inside_column_names(self) -> None:
        contract = build_contract(
            table={
                "columns": [{"name": "\u00a0First\u00a0Name\u3000", "type": "string"}]
            }
        )

        assert contract.baseline is not None
        assert contract.baseline.names == ("first\u00a0name",)

    def test_builds_non_whitespace_non_ascii_column_names(self) -> None:
        contract = build_contract(
            table={
                "columns": [
                    {"name": "caf\u00e9", "type": "string"},
                    {"name": "\u540d\u524d", "type": "string"},
                ]
            }
        )

        assert contract.baseline is not None
        assert contract.baseline.names == ("caf\u00e9", "\u540d\u524d")


BUILD_SCOPE_NAMES = [
    pytest.param("table", id="table"),
    pytest.param("defaults", id="defaults"),
]
BUILD_SCOPE_PATHS = [
    pytest.param("table", "tables[0]", id="table"),
    pytest.param("defaults", "defaults", id="defaults"),
]
SATURATING_SECONDS = [86_399_999_999_999, 86_400_000_000_000, 1e300, 1e308]
SATURATING_HOURS = [23_999_999_999, 24_000_000_000, 1e300, 1e308]


def build_contract_in(scope: str, settings: JsonObject) -> TableContract:
    return build_contract(**{scope: settings})


def problems_of_building_in(
    scope: str, settings: JsonObject
) -> tuple[ConfigProblem, ...]:
    with pytest.raises(ConfigError) as raised:
        build_contract_in(scope, settings)

    return raised.value.problems


def removal_grace(seconds: float) -> JsonObject:
    return {"removalGraceSeconds": seconds}


def lookback(hours: float) -> JsonObject:
    return {"reconcile": {"lookbackHours": hours}}


class TestDurationMaximums:
    @pytest.mark.parametrize("scope", BUILD_SCOPE_NAMES)
    def test_removal_grace_at_the_maximum_builds_exactly(self, scope: str) -> None:
        contract = build_contract_in(scope, removal_grace(2_592_000))

        assert contract.removal_grace == timedelta(seconds=2_592_000)
        assert contract.removal_grace == timedelta(days=30)

    @pytest.mark.parametrize("scope", BUILD_SCOPE_NAMES)
    def test_lookback_at_the_maximum_builds_exactly(self, scope: str) -> None:
        contract = build_contract_in(scope, lookback(1_056))

        assert contract.reconcile_lookback == timedelta(hours=1_056)
        assert contract.reconcile_lookback == timedelta(days=44)

    @pytest.mark.parametrize(("scope", "path"), BUILD_SCOPE_PATHS)
    def test_removal_grace_just_above_the_maximum_is_rejected_naming_it(
        self, scope: str, path: str
    ) -> None:
        problems = problems_of_building_in(scope, removal_grace(2_592_001))

        assert [problem.path for problem in problems] == [f"{path}.removalGraceSeconds"]
        assert "2592000" in problems[0].message

    @pytest.mark.parametrize(("scope", "path"), BUILD_SCOPE_PATHS)
    def test_lookback_just_above_the_maximum_is_rejected_naming_it(
        self, scope: str, path: str
    ) -> None:
        problems = problems_of_building_in(scope, lookback(1_057))

        assert [problem.path for problem in problems] == [
            f"{path}.reconcile.lookbackHours"
        ]
        assert "1056" in problems[0].message

    @pytest.mark.parametrize(("scope", "path"), BUILD_SCOPE_PATHS)
    @pytest.mark.parametrize("seconds", SATURATING_SECONDS)
    def test_removal_grace_that_used_to_saturate_is_rejected(
        self, scope: str, path: str, seconds: float
    ) -> None:
        problems = problems_of_building_in(scope, removal_grace(seconds))

        assert [problem.path for problem in problems] == [f"{path}.removalGraceSeconds"]

    @pytest.mark.parametrize(("scope", "path"), BUILD_SCOPE_PATHS)
    @pytest.mark.parametrize("hours", SATURATING_HOURS)
    def test_lookback_that_used_to_saturate_is_rejected(
        self, scope: str, path: str, hours: float
    ) -> None:
        problems = problems_of_building_in(scope, lookback(hours))

        assert [problem.path for problem in problems] == [
            f"{path}.reconcile.lookbackHours"
        ]


APPLICABLE_CONFIG_NAMES = frozenset({"columnAdded", "fieldAdded", "typeWidened"})
LEGAL_OVERRIDES = [
    pytest.param(kind, action, id=f"{CHANGE_KEY_BY_KIND[kind]}-{action.value}")
    for kind in ChangeKind
    for action in EvolutionAction
    if action is not EvolutionAction.APPLY
    or CHANGE_KEY_BY_KIND[kind] in APPLICABLE_CONFIG_NAMES
]


def actions_of(evolution: EvolutionPolicy) -> dict[ChangeKind, EvolutionAction]:
    return {kind: evolution.action(kind) for kind in ChangeKind}


class TestChangeKindOverrideMapping:
    def test_override_keys_are_the_config_names_of_the_change_kinds(self) -> None:
        assert {kind: kind.config_name for kind in ChangeKind} == CHANGE_KEY_BY_KIND

    @pytest.mark.parametrize("scope", BUILD_SCOPE_NAMES)
    @pytest.mark.parametrize(("kind", "action"), LEGAL_OVERRIDES)
    def test_an_override_sets_the_action_of_exactly_its_change_kind(
        self, scope: str, kind: ChangeKind, action: EvolutionAction
    ) -> None:
        untouched = actions_of(build_contract().evolution)
        overrides: JsonObject = {CHANGE_KEY_BY_KIND[kind]: action.value}

        contract = build_contract_in(scope, {"evolution": {"overrides": overrides}})

        assert actions_of(contract.evolution) == {**untouched, kind: action}


class TestSinksDoNotShapeContracts:
    @pytest.mark.parametrize(
        "sinks",
        [
            pytest.param(None, id="omitted"),
            pytest.param([], id="empty"),
            pytest.param([{"type": "log"}], id="log"),
        ],
    )
    def test_builds_the_same_contracts_and_a_registry_whatever_the_sinks(
        self, sinks: list[JsonObject] | None
    ) -> None:
        document: JsonObject = {
            "version": 1,
            "deployment": DEPLOYMENT,
            "defaults": {"database": DATABASE},
            "tables": [PARQUET_TABLE],
        }
        if sinks is not None:
            document["sinks"] = sinks

        contracts = ContractBuilder().build(ConfigLoader().parse(json.dumps(document)))

        assert contracts == build_contracts([PARQUET_TABLE])
        assert ContractRegistry(contracts).contract(DATABASE, "inventory") is not None
