import importlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import (
    MAXIMUM_LOOKBACK_HOURS,
    CrawlioConfig,
    LogSinkConfig,
)
from crawlio.config.errors import ConfigError, ConfigProblem
from crawlio.config.loader import ConfigLoader
from crawlio.config.registry import ContractRegistry, LocatedObject
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.file_format import InspectionLimits
from crawlio.domain.layout import S3Location
from crawlio.domain.reader_compatibility import Reader, ReaderSet

FIXTURES_DIRECTORY_NAME = "shared-fixtures"
FIXTURE_FILE_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*\.json")
PATH_GRAMMAR = re.compile(
    r"document|[A-Za-z][A-Za-z0-9]*(\[[0-9]+\])*(\.[A-Za-z][A-Za-z0-9]*(\[[0-9]+\])*)*"
)
BYTE_ORDER_MARK = b"\xef\xbb\xbf"
MINIMUM_VALID_FIXTURES = 32
MINIMUM_INVALID_FIXTURES = 157
MINIMUM_EXAMPLE_DOCUMENTS = 2


def find_repository_root() -> Path:
    for directory in Path(__file__).resolve().parents:
        if (directory / FIXTURES_DIRECTORY_NAME).is_dir():
            return directory

    raise FileNotFoundError(f"no {FIXTURES_DIRECTORY_NAME} directory above {__file__}")


def discover(directory: Path) -> tuple[Path, ...]:
    return tuple(sorted(directory.glob("*.json")))


def fixture_id(path: Path) -> str:
    return path.name


REPOSITORY_ROOT = find_repository_root()
CONFIG_FIXTURES = REPOSITORY_ROOT / FIXTURES_DIRECTORY_NAME / "config"
VALID_DIRECTORY = CONFIG_FIXTURES / "valid"
INVALID_DIRECTORY = CONFIG_FIXTURES / "invalid"
EXPECTATIONS_PATH = CONFIG_FIXTURES / "expectations.json"
SCHEMA_PATH = (
    REPOSITORY_ROOT / "src" / "models" / "schema" / "crawlio-config.schema.json"
)
VALID_FIXTURES = discover(VALID_DIRECTORY)
INVALID_FIXTURES = discover(INVALID_DIRECTORY)
EXAMPLE_DOCUMENTS = discover(REPOSITORY_ROOT / "examples")
ACCEPTED_DOCUMENTS = VALID_FIXTURES + EXAMPLE_DOCUMENTS


def read_expectations() -> dict[str, object]:
    content: object = json.loads(EXPECTATIONS_PATH.read_text(encoding="utf-8"))
    assert isinstance(content, dict)

    return content


EXPECTATIONS = read_expectations()
MESSAGE_KEYWORDS = {
    "invalid-json-syntax.json": "json",
    "non-standard-nan.json": "json",
    "non-standard-negative-infinity.json": "json",
    "nesting-too-deep.json": "nest",
    "removal-grace-too-large.json": "2592000",
    "lookback-too-large.json": "1056",
    "lookback-beyond-receipt-retention.json": "1056",
    "factory-time-zone.json": "zone",
    "blank-column-name.json": "blank",
    "non-ascii-whitespace-column-name.json": "blank",
    "blank-bus-name.json": "blank",
    "duplicate-filter-event.json": "PartitionAvailable",
    "duplicate-filter-origin.json": "notification",
    "duplicate-filter-mode.json": "active",
    "duplicate-column-names-after-trimming.json": "duplicate",
    "too-deeply-nested-hive-type.json": "nest",
    "null-sinks.json": "null",
    "null-table-mode.json": "null",
    "null-table-database.json": "null",
    "null-table-timezone.json": "null",
    "null-table-partition-keys.json": "null",
    "null-table-evolution.json": "null",
    "null-table-removal-grace-seconds.json": "null",
    "null-table-columns.json": "null",
    "null-partition-key-pattern.json": "null",
    "null-evolution-overrides.json": "null",
    "null-inspection-limit.json": "null",
    "null-lookback-hours.json": "null",
    "null-csv-delimiter.json": "null",
    "null-sink-filter.json": "null",
    "null-filter-events.json": "null",
    "null-bus-name.json": "null",
    "null-evolution-preset.json": "null",
    "null-compatibility-readers.json": "null",
    "null-table-compatibility.json": "null",
    "locked-preset.json": "strict",
    "unknown-reader.json": "athena-v3",
    "empty-readers.json": "at least 1",
    "duplicate-reader.json": "duplicate",
    "unknown-with-named-reader.json": "combined",
    "unknown-filter-origin.json": "operator",
    "adjacent-dots-bucket.json": "bucket",
    "hyphen-dot-bucket.json": "my-.bucket",
    "dot-hyphen-bucket.json": "my.-bucket",
    "ip-address-bucket.json": "bucket",
    "xn-prefix-bucket.json": "bucket",
    "sthree-prefix-bucket.json": "bucket",
    "amzn-s3-demo-prefix-bucket.json": "bucket",
    "s3alias-suffix-bucket.json": "bucket",
    "ol-s3-suffix-bucket.json": "bucket",
    "mrap-suffix-bucket.json": "bucket",
    "x-s3-suffix-bucket.json": "bucket",
    "table-s3-suffix-bucket.json": "bucket",
    "null-integrity.json": "null",
    "null-table-integrity.json": "null",
    "unknown-integrity-mode.json": "sha256",
    "uppercase-integrity-mode.json": "etag",
    "non-ascii-digit-in-type.json": "unexpected character",
}
MESSAGE_KEYWORD_CASES = [
    pytest.param(file_name, keyword, id=file_name)
    for file_name, keyword in MESSAGE_KEYWORDS.items()
]


@dataclass(frozen=True, slots=True)
class PatternParity:
    constant: str
    schema_path: tuple[str, ...]


def parity_id(parity: PatternParity) -> str:
    return ".".join(parity.schema_path)


PATTERN_PARITIES = (
    PatternParity("DEPLOYMENT_PATTERN", ("properties", "deployment", "pattern")),
    PatternParity("GLUE_NAME_PATTERN", ("$defs", "GlueName", "pattern")),
    PatternParity("S3_PREFIX_PATTERN", ("$defs", "S3Prefix", "pattern")),
    PatternParity(
        "PARTITION_SEGMENT_PATTERN",
        ("$defs", "PartitionKey", "properties", "segment", "pattern"),
    ),
    PatternParity(
        "RELATIVE_GLOB_PATTERN", ("$defs", "ExcludeGlobs", "items", "pattern")
    ),
    PatternParity(
        "SINGLE_LINE_PATTERN",
        ("$defs", "CsvFormat", "properties", "delimiter", "pattern"),
    ),
    PatternParity(
        "SINGLE_LINE_PATTERN",
        ("$defs", "CsvFormat", "properties", "quoteChar", "pattern"),
    ),
)
LOOKBACK_MAXIMUM_SCHEMA_PATH = (
    "$defs",
    "ReconcileSettings",
    "properties",
    "lookbackHours",
    "maximum",
)


def read_document(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def accepted_config(path: Path) -> CrawlioConfig:
    return ConfigLoader().parse(read_document(path))


def built_contracts(path: Path) -> tuple[TableContract, ...]:
    return ContractBuilder().build(accepted_config(path))


def rejection_of(path: Path) -> ConfigError:
    with pytest.raises(ConfigError) as raised:
        ConfigLoader().parse(read_document(path))

    return raised.value


def single_problem(file_name: str) -> ConfigProblem:
    problems = rejection_of(INVALID_DIRECTORY / file_name).problems
    assert len(problems) == 1, problems

    return problems[0]


def schema_value_at(schema_path: tuple[str, ...]) -> object:
    node: object = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    for key in schema_path:
        assert isinstance(node, dict), schema_path
        node = node[key]

    return node


def collect_schema_patterns(node: object) -> set[str]:
    if isinstance(node, list):
        return {pattern for child in node for pattern in collect_schema_patterns(child)}
    if not isinstance(node, dict):
        return set()

    patterns: set[str] = set()
    for key, child in node.items():
        if key == "pattern" and isinstance(child, str):
            patterns.add(child)
        else:
            patterns |= collect_schema_patterns(child)

    return patterns


def python_pattern_constants() -> set[str]:
    patterns = importlib.import_module("crawlio.config.patterns")
    values: set[str] = set()
    for name in dir(patterns):
        value: object = getattr(patterns, name)
        if name.isupper() and isinstance(value, str):
            values.add(value)

    return values


class TestCorpusIsNotVacuous:
    def test_enough_valid_fixtures_are_discovered(self) -> None:
        assert len(VALID_FIXTURES) >= MINIMUM_VALID_FIXTURES

    def test_enough_invalid_fixtures_are_discovered(self) -> None:
        assert len(INVALID_FIXTURES) >= MINIMUM_INVALID_FIXTURES

    def test_enough_example_documents_are_discovered(self) -> None:
        assert len(EXAMPLE_DOCUMENTS) >= MINIMUM_EXAMPLE_DOCUMENTS

    @pytest.mark.parametrize("path", VALID_FIXTURES + INVALID_FIXTURES, ids=fixture_id)
    def test_fixture_is_named_in_kebab_case(self, path: Path) -> None:
        assert FIXTURE_FILE_NAME.fullmatch(path.name)

    def test_valid_and_invalid_fixtures_do_not_share_names(self) -> None:
        valid_names = {path.name for path in VALID_FIXTURES}
        invalid_names = {path.name for path in INVALID_FIXTURES}

        assert valid_names.isdisjoint(invalid_names)

    @pytest.mark.parametrize("path", VALID_FIXTURES + INVALID_FIXTURES, ids=fixture_id)
    def test_fixture_is_utf8_without_a_byte_order_mark_and_ends_in_one_newline(
        self, path: Path
    ) -> None:
        content = path.read_bytes()

        assert content.decode("utf-8")
        assert not content.startswith(BYTE_ORDER_MARK)
        assert content.endswith(b"\n")
        assert not content.endswith(b"\n\n")

    def test_every_message_keyword_names_an_invalid_fixture(self) -> None:
        assert set(MESSAGE_KEYWORDS) <= {path.name for path in INVALID_FIXTURES}


class TestAcceptedDocuments:
    @pytest.mark.parametrize("path", ACCEPTED_DOCUMENTS, ids=fixture_id)
    def test_document_is_parsed_into_a_config(self, path: Path) -> None:
        config = accepted_config(path)

        assert config.tables

    @pytest.mark.parametrize("path", ACCEPTED_DOCUMENTS, ids=fixture_id)
    def test_document_builds_one_contract_per_table(self, path: Path) -> None:
        config = accepted_config(path)

        contracts = ContractBuilder().build(config)

        assert len(contracts) == len(config.tables)

    @pytest.mark.parametrize("path", ACCEPTED_DOCUMENTS, ids=fixture_id)
    def test_document_contracts_are_registered(self, path: Path) -> None:
        contracts = built_contracts(path)

        registry = ContractRegistry(contracts)

        assert registry.contracts == contracts


class TestAcceptedEdgeCases:
    def test_omitted_sinks_default_to_a_single_log_sink(self) -> None:
        config = accepted_config(VALID_DIRECTORY / "sinks-omitted.json")

        assert config.sinks == (LogSinkConfig(type="log"),)

    def test_empty_sinks_opt_out_of_every_sink(self) -> None:
        config = accepted_config(VALID_DIRECTORY / "empty-sinks.json")

        assert config.sinks == ()

    def test_integral_floats_are_stored_as_integers(self) -> None:
        (contract,) = built_contracts(VALID_DIRECTORY / "integral-float-numbers.json")

        assert contract.inspection == InspectionLimits(
            parquet_tail_bytes=72,
            text_head_bytes=1000,
            exact_count_max_bytes=2_500_000,
        )
        assert contract.removal_grace == timedelta(0)
        assert contract.reconcile_lookback == timedelta(hours=24)

    def test_limits_at_their_minimums_are_kept(self) -> None:
        (contract,) = built_contracts(VALID_DIRECTORY / "limits-at-minimum.json")

        assert contract.inspection == InspectionLimits(
            parquet_tail_bytes=8, text_head_bytes=1, exact_count_max_bytes=1
        )

    def test_duration_limits_at_their_maximums_are_kept(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "duration-limits-at-maximum.json")

        assert len(contracts) == 2
        for contract in contracts:
            assert contract.removal_grace == timedelta(days=30)
            assert contract.reconcile_lookback == timedelta(hours=1056)

    def test_non_ascii_column_names_are_kept(self) -> None:
        (contract,) = built_contracts(VALID_DIRECTORY / "non-ascii-column-names.json")

        assert contract.baseline is not None
        assert contract.baseline.names == ("caf\u00e9", "\u540d\u524d")

    def test_bucket_root_location_has_an_empty_prefix(self) -> None:
        (contract,) = built_contracts(VALID_DIRECTORY / "bucket-root-location.json")

        assert contract.location == S3Location("example-lake", "")
        assert contract.location.uri == "s3://example-lake/"

    def test_bucket_root_location_tracks_every_key_of_the_bucket(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "bucket-root-location.json")

        resolution = ContractRegistry(contracts).resolve("example-lake", "part-0.json")

        assert isinstance(resolution, LocatedObject)
        assert resolution.relative == "part-0.json"

    def test_location_prefix_with_a_line_break_is_kept(self) -> None:
        (contract,) = built_contracts(
            VALID_DIRECTORY / "location-prefix-with-line-break.json"
        )

        assert contract.location == S3Location("example-lake", "la\nke/")

    def test_location_prefix_with_a_line_break_tracks_the_keys_below_it(self) -> None:
        contracts = built_contracts(
            VALID_DIRECTORY / "location-prefix-with-line-break.json"
        )

        resolution = ContractRegistry(contracts).resolve(
            "example-lake", "la\nke/part-0.parquet"
        )

        assert isinstance(resolution, LocatedObject)
        assert resolution.relative == "part-0.parquet"

    def test_partition_index_name_keeps_its_spaces(self) -> None:
        (contract,) = built_contracts(
            VALID_DIRECTORY / "partition-index-name-with-spaces.json"
        )

        assert contract.partition_index_name == "My Index.v2"

    def test_tables_without_an_evolution_preset_get_the_built_in_one(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "auto-preset-by-default.json")

        assert len(contracts) == 2
        for contract in contracts:
            assert contract.evolution.preset is EvolutionPolicy().preset
            assert contract.evolution.preset is EvolutionPreset.AUTO
            assert contract.evolution.readers == ReaderSet.unknown()

    def test_table_level_overrides_use_the_strict_preset_and_inherit_the_rest(
        self,
    ) -> None:
        contracts = {
            contract.name: contract
            for contract in built_contracts(
                VALID_DIRECTORY / "table-level-overrides.json"
            )
        }

        assert contracts["inventory"].evolution.preset is EvolutionPreset.STRICT
        assert contracts["customers"].evolution.preset is EvolutionPreset.MANUAL

    def test_default_readers_apply_to_every_table_that_names_none(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "named-readers.json")

        assert [contract.evolution.readers for contract in contracts] == [
            ReaderSet((Reader.ATHENA_V3, Reader.SPARK_3_5)),
            ReaderSet((Reader.ATHENA_V3, Reader.SPARK_3_5)),
        ]

    def test_table_readers_replace_the_default_readers(self) -> None:
        contracts = {
            contract.name: contract
            for contract in built_contracts(
                VALID_DIRECTORY / "table-level-readers-override.json"
            )
        }

        assert contracts["inventory"].evolution.readers == ReaderSet((Reader.SPARK_4,))
        assert contracts["customers"].evolution.readers == ReaderSet(
            (Reader.ATHENA_V3, Reader.HIVE_3)
        )
        assert contracts["rates"].evolution.readers == ReaderSet.unknown()

    def test_the_operator_origin_is_accepted_in_sink_filters(self) -> None:
        config = accepted_config(VALID_DIRECTORY / "operator-origin-filter.json")

        assert [sink.filter.origins for sink in config.sinks if sink.filter] == [
            ("operator",),
            ("notification", "reconcile", "operator"),
        ]

    def test_table_settings_apply_without_any_default_settings(self) -> None:
        contracts = {
            contract.name: contract
            for contract in built_contracts(
                VALID_DIRECTORY / "table-settings-without-defaults.json"
            )
        }

        assert contracts["inventory"].reconcile_lookback == timedelta(hours=6)
        assert contracts["customers"].evolution.readers == ReaderSet(
            (Reader.ATHENA_V3, Reader.SPARK_4)
        )
        assert (
            contracts["orders"].evolution.action(ChangeKind.COLUMN_ADDED)
            is EvolutionAction.PROPOSE
        )

    def test_table_settings_do_not_reach_the_tables_that_set_nothing(self) -> None:
        contracts = {
            contract.name: contract
            for contract in built_contracts(
                VALID_DIRECTORY / "table-settings-without-defaults.json"
            )
        }

        assert contracts["rates"].reconcile_lookback == timedelta(hours=72)
        assert contracts["rates"].evolution == EvolutionPolicy()
        assert contracts["customers"].reconcile_lookback == timedelta(hours=72)
        assert contracts["orders"].evolution.readers == ReaderSet.unknown()
        assert contracts["inventory"].evolution == EvolutionPolicy()


class TestBucketNameFixtures:
    def test_bucket_names_at_the_length_limits_are_kept(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "bucket-name-length-limits.json")

        assert [len(contract.location.bucket) for contract in contracts] == [3, 63]

    def test_dotted_bucket_names_are_kept(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "dotted-bucket-name.json")

        assert [contract.location.bucket for contract in contracts] == [
            "example.lake",
            "1.2.3.4.5",
        ]

    def test_bucket_names_resembling_reserved_affixes_are_kept(self) -> None:
        contracts = built_contracts(
            VALID_DIRECTORY / "bucket-names-resembling-reserved-affixes.json"
        )

        assert [contract.location.bucket for contract in contracts] == [
            "xn-example-lake",
            "sthree",
            "example-s3alias-lake",
            "example-mrap",
            "example--x-s3-lake",
        ]


class TestIntegrityFixtures:
    def test_integrity_is_inherited_from_defaults_and_overridden_by_a_table(
        self,
    ) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "integrity-modes.json")

        assert {contract.name: contract.integrity for contract in contracts} == {
            "inventory": "sha256",
            "rates": "etag",
        }

    def test_integrity_defaults_to_etag_when_no_level_sets_it(self) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "minimal.json")

        assert [contract.integrity for contract in contracts] == ["etag"]

    def test_integrity_is_kept_next_to_every_evolution_preset(self) -> None:
        contracts = built_contracts(
            VALID_DIRECTORY / "integrity-with-every-preset.json"
        )

        assert {
            contract.name: (contract.evolution.preset, contract.integrity)
            for contract in contracts
        } == {
            "inventory": (EvolutionPreset.AUTO, "etag"),
            "rates": (EvolutionPreset.ADDITIVE, "sha256"),
            "customers": (EvolutionPreset.MANUAL, "sha256"),
            "orders": (EvolutionPreset.STRICT, "etag"),
        }

    def test_shadow_tables_override_and_inherit_integrity_like_active_ones(
        self,
    ) -> None:
        contracts = built_contracts(VALID_DIRECTORY / "integrity-in-shadow-table.json")

        assert {
            contract.qualified_name: (contract.mode, contract.integrity)
            for contract in contracts
        } == {
            "example_lake.inventory": (TableMode.ACTIVE, "sha256"),
            "example_shadow.inventory": (TableMode.SHADOW, "etag"),
            "example_shadow.customers": (TableMode.SHADOW, "sha256"),
        }


class TestExpectationsManifest:
    def test_every_invalid_fixture_has_an_expectation(self) -> None:
        missing = {path.name for path in INVALID_FIXTURES} - set(EXPECTATIONS)

        assert not missing

    def test_every_expectation_names_an_invalid_fixture(self) -> None:
        stale = set(EXPECTATIONS) - {path.name for path in INVALID_FIXTURES}

        assert not stale

    @pytest.mark.parametrize("file_name", sorted(EXPECTATIONS))
    def test_expected_path_follows_the_problem_path_grammar(
        self, file_name: str
    ) -> None:
        expected = EXPECTATIONS[file_name]

        assert isinstance(expected, str)
        assert PATH_GRAMMAR.fullmatch(expected)

    def test_manifest_is_written_in_canonical_form(self) -> None:
        canonical = json.dumps(EXPECTATIONS, indent=2, sort_keys=True) + "\n"

        assert EXPECTATIONS_PATH.read_text(encoding="utf-8") == canonical


class TestInvalidFixtures:
    @pytest.mark.parametrize("path", INVALID_FIXTURES, ids=fixture_id)
    def test_fixture_is_rejected_with_exactly_one_problem(self, path: Path) -> None:
        problems = rejection_of(path).problems

        assert len(problems) == 1, problems

    @pytest.mark.parametrize("path", INVALID_FIXTURES, ids=fixture_id)
    def test_problem_is_reported_at_the_expected_location(self, path: Path) -> None:
        problem = single_problem(path.name)

        assert problem.path == EXPECTATIONS[path.name]

    @pytest.mark.parametrize(("file_name", "keyword"), MESSAGE_KEYWORD_CASES)
    def test_problem_message_names_the_violation(
        self, file_name: str, keyword: str
    ) -> None:
        problem = single_problem(file_name)

        assert keyword.lower() in problem.message.lower()


class TestSharedPatterns:
    @pytest.mark.parametrize("parity", PATTERN_PARITIES, ids=parity_id)
    def test_python_pattern_is_identical_to_the_schema_pattern(
        self, parity: PatternParity
    ) -> None:
        patterns = importlib.import_module("crawlio.config.patterns")

        python_pattern: object = getattr(patterns, parity.constant, None)

        assert python_pattern == schema_value_at(parity.schema_path)

    def test_every_schema_pattern_has_a_python_constant_and_vice_versa(self) -> None:
        assert python_pattern_constants() == collect_schema_patterns(
            json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        )


class TestSharedLimits:
    def test_python_lookback_maximum_is_identical_to_the_schema_maximum(self) -> None:
        schema_maximum = schema_value_at(LOOKBACK_MAXIMUM_SCHEMA_PATH)

        assert schema_maximum == MAXIMUM_LOOKBACK_HOURS
