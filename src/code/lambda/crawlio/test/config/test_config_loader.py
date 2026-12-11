import json
import re
import string
import zoneinfo
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError, dataclass
from datetime import timedelta
from importlib import import_module
from types import ModuleType

import pytest
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import (
    CrawlioConfig,
    CsvFormatConfig,
    DefaultsConfig,
    EventBridgeSinkConfig,
    JsonFormatConfig,
    LogSinkConfig,
    ParquetFormatConfig,
    TableConfig,
)
from crawlio.config.errors import ConfigError, ConfigProblem
from crawlio.config.loader import ConfigLoader
from crawlio.config.rules import ConfigRules
from crawlio.domain.evolution import APPLICABLE_KINDS, ChangeKind
from crawlio.domain.hive_types import HiveTypeError, HiveTypeParser
from crawlio.domain.layout import is_valid_bucket_name
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.retention import MAXIMUM_RECONCILE_LOOKBACK
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

FULL_EXAMPLE_DOCUMENT = r"""
{
  "version": 1,
  "deployment": "example-prod",
  "defaults": {
    "database": "example_lake",
    "mode": "active",
    "timezone": "America/Chicago",
    "partitionKeys": [
      { "name": "arrivalyear", "segment": "arrivalYear={value}", "pattern": "\\d{4}" },
      { "name": "arrivalmonth", "segment": "arrivalMonth={value}", "pattern": "\\d{2}" },
      { "name": "arrivalday", "segment": "arrivalDay={value}", "pattern": "\\d{2}" },
      { "name": "arrivalhour", "segment": "arrivalHour={value}", "pattern": "\\d{2}" }
    ],
    "partitionIndex": { "name": "crawler_partition_index" },
    "evolution": { "preset": "manual", "overrides": {}, "bootstrap": false },
    "inspection": { "parquetTailBytes": 65536, "textHeadBytes": 65536, "exactCountMaxBytes": 8388608 },
    "removalGraceSeconds": 1800,
    "reconcile": { "lookbackHours": 72 }
  },
  "tables": [
    { "name": "inventory", "location": "s3://example-lake/lake/inventory/", "format": { "type": "parquet" } },
    {
      "name": "rates",
      "location": "s3://example-lake/lake/rates/",
      "format": { "type": "csv", "delimiter": ",", "headerLines": 1, "quoteChar": null, "compression": "none" },
      "columns": [ { "name": "comp_cd", "type": "string" }, { "name": "rate", "type": "double" } ]
    },
    {
      "name": "customers",
      "location": "s3://example-lake/lake/customers/",
      "format": { "type": "json", "compression": "gzip" },
      "evolution": { "preset": "additive" },
      "exclude": ["**/*.tmp"]
    }
  ],
  "sinks": [ { "type": "log" }, { "type": "eventbridge", "busName": "crawlio-events", "filter": { "events": ["PartitionAvailable", "SchemaChanged", "SchemaQuarantined"], "origins": ["notification", "reconcile"], "modes": ["active"] } } ]
}
"""

LAKE = "s3://example-lake/lake/"
DEPLOYMENT_PATTERN = r"[a-z0-9][a-z0-9-]{1,62}"
IDENTIFIER_PATTERN = r"[a-z0-9_]{1,255}"
BUCKET_PATTERN = r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"
LOCATION_SEGMENT_PATTERN = r"[a-z0-9_=-]{1,12}"
RESERVED_BUCKET_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")
RESERVED_BUCKET_SUFFIXES = ("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")
BUCKET_CHARACTERS = string.ascii_letters + string.digits + "._-"
BUCKET_BODY_CHARACTERS = string.ascii_lowercase + string.digits + ".-"
OLD_S3_PREFIX_PATTERN = r"^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/([^/]+/)*$"
FORMERLY_PATTERN_REJECTED_BUCKETS = [
    pytest.param("Example-Lake", id="uppercase"),
    pytest.param("example_lake", id="underscore"),
    pytest.param("a", id="one-character"),
    pytest.param("ab", id="two-characters"),
    pytest.param("b" * 64, id="sixty-four-characters"),
    pytest.param("b" * 255, id="two-hundred-fifty-five-characters"),
    pytest.param("example-lake-", id="trailing-hyphen"),
    pytest.param("-example-lake", id="leading-hyphen"),
    pytest.param(".example-lake", id="leading-dot"),
    pytest.param("example-lake.", id="trailing-dot"),
    pytest.param("a.-", id="dot-next-to-a-hyphen-closing-the-name"),
    pytest.param("ex\u00e4mple-lake", id="non-ascii"),
]
DOT_NEXT_TO_HYPHEN_BUCKETS = ("my-.bucket", "my.-bucket")
BUCKETS_WITH_A_DOT_AND_A_HYPHEN_APART = ("a.b-c", "a-b.c", "my--bucket", "my.bucket")
RULE_REJECTED_BUCKETS = (
    "example..lake",
    *DOT_NEXT_TO_HYPHEN_BUCKETS,
    "192.168.5.4",
    *(f"{prefix}example-lake" for prefix in RESERVED_BUCKET_PREFIXES),
    *(f"example-lake{suffix}" for suffix in RESERVED_BUCKET_SUFFIXES),
)
INTEGRITY_MODES = ("etag", "sha256")
NOT_INTEGRITY_MODE = r"string|etag|sha256"

EVENT_NAMES = (
    "PartitionAvailable",
    "SchemaChanged",
    "SchemaChangeProposed",
    "SchemaQuarantined",
    "ObjectRejected",
    "PartitionEmptyCandidate",
    "PartitionRemoved",
    "LayoutViolation",
)
CHANGE_KINDS = (
    "columnAdded",
    "fieldAdded",
    "typeWidened",
    "typeNarrowerInFile",
    "typeConflict",
    "positionMismatch",
    "columnMissing",
    "fieldMissing",
    "fieldCaseMismatch",
)
ADDITIVE_CHANGE_KINDS = ("columnAdded", "fieldAdded", "typeWidened")
NON_ADDITIVE_CHANGE_KINDS = tuple(
    kind for kind in CHANGE_KINDS if kind not in ADDITIVE_CHANGE_KINDS
)
EVOLUTION_PRESETS = ("auto", "additive", "manual", "strict")
ORIGIN_NAMES = ("notification", "reconcile", "operator")
READER_NAMES = ("unknown", "athena-v3", "spark-3.5", "spark-4", "hive-3")
NAMED_READER_NAMES = tuple(name for name in READER_NAMES if name != "unknown")

REQUIRED = r"required"
UNKNOWN_KEY = r"extra|not permitted|unknown|unexpected"
NOT_INTEGER = r"integer"
NOT_STRING = r"string"
NOT_BOOLEAN = r"bool"
NOT_ARRAY = r"array|list|tuple"
NOT_OBJECT = r"object|dict"
PATTERN_MISMATCH = r"match|pattern"
TOO_SMALL = r"greater than or equal|at least|minimum|positive|must hold|>="
EMPTY = r"at least 1|empty|blank|minimum"
BLANK = r"blank"
LOCATION_PROBLEM = r"location|s3|match|slash|bucket|segment|prefix"
DUPLICATE = r"duplicate|unique|already"

OPTIONAL_SETTING_KEYS = (
    "mode",
    "timezone",
    "partitionKeys",
    "partitionIndex",
    "evolution",
    "compatibility",
    "inspection",
    "removalGraceSeconds",
    "reconcile",
)
AVAILABLE_TIME_ZONES = frozenset(zoneinfo.available_timezones())
PLACEHOLDER_TIME_ZONES = ("Factory", "localtime", "posixrules")
LINK_TIME_ZONES = ("US/Eastern", "Asia/Calcutta", "Etc/GMT+5", "GMT", "UTC", "EST5EDT")
CASE_CHANGES: tuple[Callable[[str], str], ...] = (str.lower, str.upper, str.swapcase)

type JsonValue = (
    None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)
type JsonLocation = tuple[str | int, ...]


def table(**changes: object) -> dict[str, object]:
    return {
        "name": "inventory",
        "location": "s3://example-lake/lake/inventory/",
        "format": {"type": "parquet"},
        **changes,
    }


def table_at(name: str, location: str, **changes: object) -> dict[str, object]:
    return table(name=name, location=location, **changes)


def column(name: str, type_name: str) -> dict[str, object]:
    return {"name": name, "type": type_name}


def csv_table(**changes: object) -> dict[str, object]:
    return table(
        **{
            "name": "rates",
            "location": "s3://example-lake/lake/rates/",
            "format": {"type": "csv"},
            "columns": [column("comp_cd", "string")],
            **changes,
        }
    )


def json_table(**changes: object) -> dict[str, object]:
    return table(
        **{
            "name": "customers",
            "location": "s3://example-lake/lake/customers/",
            "format": {"type": "json"},
            **changes,
        }
    )


def partition_key(name: str, segment: str, **changes: object) -> dict[str, object]:
    return {"name": name, "segment": segment, **changes}


def log_sink(**changes: object) -> dict[str, object]:
    return {"type": "log", **changes}


def bus_sink(**changes: object) -> dict[str, object]:
    return {"type": "eventbridge", "busName": "crawlio-events", **changes}


def defaults(**changes: object) -> dict[str, object]:
    return {"database": "example_lake", **changes}


def document(**changes: object) -> dict[str, object]:
    return {
        "version": 1,
        "deployment": "example-dev",
        "defaults": defaults(),
        "tables": [table()],
        **changes,
    }


def document_with_defaults(**changes: object) -> dict[str, object]:
    return document(defaults=defaults(**changes))


def document_with_table(**changes: object) -> dict[str, object]:
    return document(tables=[table(**changes)])


def document_with_tables(*tables: dict[str, object]) -> dict[str, object]:
    return document(tables=list(tables))


def without(content: dict[str, object], key: str) -> dict[str, object]:
    return {name: value for name, value in content.items() if name != key}


def present[T](value: T | None) -> T:
    assert value is not None

    return value


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def parse(content: dict[str, object]) -> CrawlioConfig:
    return ConfigLoader().parse(json.dumps(content))


def problems_in_text(text: str) -> tuple[ConfigProblem, ...]:
    with pytest.raises(ConfigError) as raised:
        ConfigLoader().parse(text)

    return raised.value.problems


def problems_for(content: object) -> tuple[ConfigProblem, ...]:
    return problems_in_text(json.dumps(content))


def paths_of(problems: tuple[ConfigProblem, ...]) -> list[str]:
    return sorted(problem.path for problem in problems)


def matches(message: str, pattern: str) -> bool:
    return re.search(pattern, message, re.IGNORECASE) is not None


def reported(problems: tuple[ConfigProblem, ...], path: str, pattern: str) -> bool:
    return any(
        problem.path == path and matches(problem.message, pattern)
        for problem in problems
    )


def hive_error_message(type_text: str) -> str:
    with pytest.raises(HiveTypeError) as raised:
        HiveTypeParser().parse(type_text)

    return str(raised.value)


def has_no_optional_settings(settings: DefaultsConfig | TableConfig) -> bool:
    return all(
        value is None
        for value in (
            settings.mode,
            settings.timezone,
            settings.partition_keys,
            settings.partition_index,
            settings.evolution,
            settings.inspection,
            settings.removal_grace_seconds,
            settings.reconcile,
        )
    )


def settings_in(config: CrawlioConfig, scope: str) -> DefaultsConfig | TableConfig:
    return config.defaults if scope == "defaults" else config.tables[0]


def location_of(bucket: str, segments: list[str]) -> str:
    return f"s3://{bucket}/" + "".join(f"{segment}/" for segment in segments)


def built_buckets(content: dict[str, object]) -> list[str]:
    try:
        config = parse(content)
    except ConfigError:
        return []

    return [contract.location.bucket for contract in ContractBuilder().build(config)]


def location_problem_paths(location: str) -> list[str]:
    try:
        parse(document_with_table(location=location))
    except ConfigError as error:
        return paths_of(error.problems)

    return []


def former_pattern_and_bucket_rule_accept(location: str) -> bool:
    if re.fullmatch(OLD_S3_PREFIX_PATTERN, location) is None:
        return False

    return is_valid_bucket_name(location.removeprefix("s3://").partition("/")[0])


def invalid_bucket_message_start(bucket: str) -> str:
    return f"bucket {bucket!r} is not a valid S3 bucket name"


def names_every_integrity_mode(message: str) -> bool:
    return all(mode in message for mode in INTEGRITY_MODES)


def config_error_of(text: str) -> ConfigError | None:
    try:
        ConfigLoader().parse(text)
    except ConfigError as error:
        return error

    return None


def locations_in(
    content: JsonValue, prefix: JsonLocation = ()
) -> Iterator[JsonLocation]:
    yield prefix
    if isinstance(content, dict):
        for key, value in content.items():
            yield from locations_in(value, (*prefix, key))
    if isinstance(content, list):
        for index, value in enumerate(content):
            yield from locations_in(value, (*prefix, index))


def replaced_at(
    content: JsonValue, location: JsonLocation, replacement: JsonValue
) -> JsonValue:
    if not location:
        return replacement
    step, *remaining = location
    if isinstance(content, dict):
        return {
            key: replaced_at(value, tuple(remaining), replacement)
            if key == step
            else value
            for key, value in content.items()
        }
    if isinstance(content, list):
        return [
            replaced_at(item, tuple(remaining), replacement) if index == step else item
            for index, item in enumerate(content)
        ]

    return content


def evolution_in_defaults(evolution: dict[str, object]) -> dict[str, object]:
    return document_with_defaults(evolution=evolution)


def evolution_in_table(evolution: dict[str, object]) -> dict[str, object]:
    return document_with_table(evolution=evolution)


def compatibility_in_defaults(compatibility: object) -> dict[str, object]:
    return document_with_defaults(compatibility=compatibility)


def compatibility_in_table(compatibility: object) -> dict[str, object]:
    return document_with_table(compatibility=compatibility)


def forms_reader_set(names: list[str]) -> bool:
    try:
        ReaderSet(tuple(Reader(name) for name in names))
    except ValueError:
        return False

    return True


SETTING_SCOPES = [
    pytest.param(document_with_defaults, "defaults", id="defaults"),
    pytest.param(document_with_table, "tables[0]", id="table"),
]
EVOLUTION_SCOPES = [
    pytest.param(evolution_in_defaults, "defaults.evolution", id="defaults"),
    pytest.param(evolution_in_table, "tables[0].evolution", id="table"),
]
COMPATIBILITY_SCOPES = [
    pytest.param(compatibility_in_defaults, "defaults.compatibility", id="defaults"),
    pytest.param(compatibility_in_table, "tables[0].compatibility", id="table"),
]

deployment_names = st.from_regex(DEPLOYMENT_PATTERN, fullmatch=True)
identifier_names = st.from_regex(IDENTIFIER_PATTERN, fullmatch=True)
bucket_names = st.from_regex(BUCKET_PATTERN, fullmatch=True).filter(
    is_valid_bucket_name
)
affixed_bucket_names = st.builds(
    lambda prefix, body, suffix: prefix + body + suffix,
    st.sampled_from(("", *RESERVED_BUCKET_PREFIXES)),
    st.text(alphabet=BUCKET_BODY_CHARACTERS, min_size=1, max_size=30),
    st.sampled_from(("", *RESERVED_BUCKET_SUFFIXES)),
)
ipv4_shaped_bucket_names = st.lists(
    st.text(alphabet=string.digits, min_size=1, max_size=4), min_size=3, max_size=5
).map(".".join)
bucket_names_by_length = st.integers(min_value=1, max_value=70).map(
    lambda length: "b" * length
)
candidate_buckets = st.one_of(
    st.text(alphabet=BUCKET_CHARACTERS, min_size=1, max_size=70),
    affixed_bucket_names,
    ipv4_shaped_bucket_names,
    bucket_names_by_length,
    bucket_names,
)
location_segments = st.lists(
    st.from_regex(LOCATION_SEGMENT_PATTERN, fullmatch=True), min_size=1, max_size=4
)
structured_locations = st.builds(
    lambda scheme, bucket, segments, ending: (
        f"{scheme}{bucket}/" + "/".join(segments) + ending
    ),
    st.sampled_from(("s3://", "S3://", "s3:/", "gs://", "")),
    candidate_buckets,
    st.lists(st.text(alphabet="ab \n\u00e9", max_size=3), max_size=3),
    st.sampled_from(("", "/", "//", "\n", " ")),
)
unstructured_locations = st.text(alphabet="s3:/ab.-_A \n", max_size=24)
locations_near_the_shape = st.one_of(structured_locations, unstructured_locations)
inline_characters = st.characters(exclude_characters="\r\n", exclude_categories=["Cs"])
segment_affixes = st.text(alphabet="abcXYZ019_=-", max_size=10)
location_names = st.from_regex(LOCATION_SEGMENT_PATTERN, fullmatch=True)
time_zones_in_the_wrong_case = (
    st.tuples(
        st.sampled_from(sorted(AVAILABLE_TIME_ZONES)), st.sampled_from(CASE_CHANGES)
    )
    .map(lambda pair: pair[1](pair[0]))
    .filter(lambda name: name not in AVAILABLE_TIME_ZONES)
)
unknown_time_zones = st.text().filter(lambda name: name not in AVAILABLE_TIME_ZONES)
geographic_time_zones = st.sampled_from(
    sorted(AVAILABLE_TIME_ZONES - frozenset(PLACEHOLDER_TIME_ZONES))
)
reader_name_lists = st.lists(st.sampled_from([*READER_NAMES, "flink"]), max_size=6)
json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12),
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.text(max_size=12), children, max_size=3)
    ),
    max_leaves=6,
)
EXAMPLE_CONTENT: JsonValue = json.loads(FULL_EXAMPLE_DOCUMENT)
EXAMPLE_LOCATIONS = tuple(locations_in(EXAMPLE_CONTENT))


@st.composite
def mutated_documents(draw: st.DrawFn) -> str:
    location = draw(st.sampled_from(EXAMPLE_LOCATIONS))
    replacement = draw(json_values)

    return json.dumps(replaced_at(EXAMPLE_CONTENT, location, replacement))


class TestParsedDocument:
    def test_parses_minimal_document_into_typed_models(self) -> None:
        config = parse(document())

        assert isinstance(config, CrawlioConfig)
        assert config.version == 1
        assert config.deployment == "example-dev"
        assert config.defaults.database == "example_lake"
        assert len(config.tables) == 1
        assert config.tables[0].name == "inventory"
        assert config.tables[0].location == "s3://example-lake/lake/inventory/"
        assert isinstance(config.tables[0].format, ParquetFormatConfig)
        assert config.sinks == (LogSinkConfig(type="log"),)

    def test_leaves_omitted_optional_settings_unset(self) -> None:
        config = parse(document())
        inventory = config.tables[0]

        assert has_no_optional_settings(config.defaults)
        assert has_no_optional_settings(inventory)
        assert inventory.database is None
        assert inventory.columns is None
        assert inventory.exclude is None

    def test_parses_full_example_defaults(self) -> None:
        defaults_config = ConfigLoader().parse(FULL_EXAMPLE_DOCUMENT).defaults

        assert defaults_config.database == "example_lake"
        assert defaults_config.mode == "active"
        assert defaults_config.timezone == "America/Chicago"
        assert [
            (key.name, key.segment, key.pattern)
            for key in present(defaults_config.partition_keys)
        ] == [
            ("arrivalyear", "arrivalYear={value}", r"\d{4}"),
            ("arrivalmonth", "arrivalMonth={value}", r"\d{2}"),
            ("arrivalday", "arrivalDay={value}", r"\d{2}"),
            ("arrivalhour", "arrivalHour={value}", r"\d{2}"),
        ]
        assert (
            present(defaults_config.partition_index).name == "crawler_partition_index"
        )
        assert present(defaults_config.evolution).preset == "manual"
        assert present(defaults_config.evolution).overrides == {}
        assert present(defaults_config.evolution).bootstrap is False
        assert present(defaults_config.inspection).parquet_tail_bytes == 65536
        assert present(defaults_config.inspection).text_head_bytes == 65536
        assert present(defaults_config.inspection).exact_count_max_bytes == 8388608
        assert defaults_config.removal_grace_seconds == 1800
        assert present(defaults_config.reconcile).lookback_hours == 72

    def test_parses_full_example_tables(self) -> None:
        config = ConfigLoader().parse(FULL_EXAMPLE_DOCUMENT)
        inventory, rates, customers = config.tables

        assert config.version == 1
        assert config.deployment == "example-prod"
        assert [table_config.name for table_config in config.tables] == [
            "inventory",
            "rates",
            "customers",
        ]
        assert rates.location == "s3://example-lake/lake/rates/"
        assert isinstance(inventory.format, ParquetFormatConfig)
        assert isinstance(rates.format, CsvFormatConfig)
        assert rates.format.delimiter == ","
        assert rates.format.header_lines == 1
        assert rates.format.quote_char is None
        assert rates.format.compression == "none"
        assert [(item.name, item.type) for item in present(rates.columns)] == [
            ("comp_cd", "string"),
            ("rate", "double"),
        ]
        assert isinstance(customers.format, JsonFormatConfig)
        assert customers.format.compression == "gzip"
        assert present(customers.evolution).preset == "additive"
        assert present(customers.evolution).overrides is None
        assert present(customers.evolution).bootstrap is None
        assert customers.exclude == ("**/*.tmp",)

    def test_parses_full_example_sinks(self) -> None:
        log, eventbridge = ConfigLoader().parse(FULL_EXAMPLE_DOCUMENT).sinks

        assert isinstance(log, LogSinkConfig)
        assert log.filter is None
        assert isinstance(eventbridge, EventBridgeSinkConfig)
        assert eventbridge.bus_name == "crawlio-events"
        assert present(eventbridge.filter).events == (
            "PartitionAvailable",
            "SchemaChanged",
            "SchemaQuarantined",
        )
        assert present(eventbridge.filter).origins == ("notification", "reconcile")
        assert present(eventbridge.filter).modes == ("active",)

    def test_parses_lists_into_tuples(self) -> None:
        config = ConfigLoader().parse(FULL_EXAMPLE_DOCUMENT)
        rates = config.tables[1]
        customers = config.tables[2]
        eventbridge = config.sinks[1]

        assert isinstance(config.tables, tuple)
        assert isinstance(config.sinks, tuple)
        assert isinstance(config.defaults.partition_keys, tuple)
        assert isinstance(rates.columns, tuple)
        assert isinstance(customers.exclude, tuple)
        assert isinstance(eventbridge, EventBridgeSinkConfig)
        assert isinstance(present(eventbridge.filter).events, tuple)
        assert isinstance(present(eventbridge.filter).origins, tuple)
        assert isinstance(present(eventbridge.filter).modes, tuple)

    def test_parsed_config_is_immutable(self) -> None:
        config = parse(document())

        with pytest.raises(ValidationError):
            assign(config, "deployment", "other-deployment")

    def test_parses_every_shared_setting_on_a_table(self) -> None:
        config = parse(
            document_with_table(
                database="other_lake",
                mode="shadow",
                timezone="UTC",
                partitionKeys=[
                    partition_key("dt", "dt={value}", pattern=r"\d{8}"),
                    partition_key("region", "{value}"),
                ],
                partitionIndex={"name": "table_index"},
                evolution={
                    "preset": "strict",
                    "overrides": {"typeConflict": "ignore", "columnAdded": "apply"},
                    "bootstrap": True,
                },
                inspection={
                    "parquetTailBytes": 1024,
                    "textHeadBytes": 2048,
                    "exactCountMaxBytes": 4096,
                },
                removalGraceSeconds=60,
                reconcile={"lookbackHours": 24},
            )
        )
        inventory = config.tables[0]

        assert inventory.database == "other_lake"
        assert inventory.mode == "shadow"
        assert inventory.timezone == "UTC"
        assert [
            (key.name, key.segment, key.pattern)
            for key in present(inventory.partition_keys)
        ] == [("dt", "dt={value}", r"\d{8}"), ("region", "{value}", None)]
        assert present(inventory.partition_index).name == "table_index"
        assert present(inventory.evolution).preset == "strict"
        assert present(inventory.evolution).overrides == {
            "typeConflict": "ignore",
            "columnAdded": "apply",
        }
        assert present(inventory.evolution).bootstrap is True
        assert present(inventory.inspection).parquet_tail_bytes == 1024
        assert present(inventory.inspection).text_head_bytes == 2048
        assert present(inventory.inspection).exact_count_max_bytes == 4096
        assert inventory.removal_grace_seconds == 60
        assert present(inventory.reconcile).lookback_hours == 24

    def test_keeps_defaults_and_tables_apart_without_merging_them(self) -> None:
        config = parse(
            document(
                defaults=defaults(mode="active", timezone="UTC"),
                tables=[
                    table(timezone="America/Chicago"),
                    table_at("rates", LAKE + "rates/"),
                ],
            )
        )

        assert config.defaults.timezone == "UTC"
        assert config.tables[0].timezone == "America/Chicago"
        assert config.tables[1].timezone is None
        assert config.tables[0].mode is None


class TestParsedSettings:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("preset", EVOLUTION_PRESETS)
    def test_accepts_each_evolution_preset(
        self, build: Callable[..., dict[str, object]], scope: str, preset: str
    ) -> None:
        config = parse(build(evolution={"preset": preset}))

        assert present(settings_in(config, scope).evolution).preset == preset

    @pytest.mark.parametrize("mode", ["active", "shadow"])
    def test_accepts_each_mode(self, mode: str) -> None:
        config = parse(document_with_table(mode=mode, database="other_lake"))

        assert config.tables[0].mode == mode

    @pytest.mark.parametrize("timezone", ["UTC", "America/Chicago", "Europe/Berlin"])
    def test_accepts_valid_iana_time_zones(self, timezone: str) -> None:
        config = parse(document_with_defaults(timezone=timezone))

        assert config.defaults.timezone == timezone

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_accepts_the_lowest_allowed_numbers(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        config = parse(
            build(
                inspection={
                    "parquetTailBytes": 8,
                    "textHeadBytes": 1,
                    "exactCountMaxBytes": 1,
                },
                removalGraceSeconds=0,
                reconcile={"lookbackHours": 1},
            )
        )
        settings = config.defaults if scope == "defaults" else config.tables[0]

        assert present(settings.inspection).parquet_tail_bytes == 8
        assert present(settings.inspection).text_head_bytes == 1
        assert present(settings.inspection).exact_count_max_bytes == 1
        assert settings.removal_grace_seconds == 0
        assert present(settings.reconcile).lookback_hours == 1

    def test_accepts_an_empty_inspection_and_reconcile_object(self) -> None:
        config = parse(document_with_defaults(inspection={}, reconcile={}))

        assert present(config.defaults.inspection).parquet_tail_bytes is None
        assert present(config.defaults.inspection).text_head_bytes is None
        assert present(config.defaults.inspection).exact_count_max_bytes is None
        assert present(config.defaults.reconcile).lookback_hours is None

    def test_accepts_an_empty_partition_key_list_as_unpartitioned(self) -> None:
        config = parse(document_with_table(partitionKeys=[]))

        assert config.tables[0].partition_keys == ()

    def test_accepts_positional_and_hive_partition_key_segments(self) -> None:
        config = parse(
            document_with_defaults(
                partitionKeys=[
                    partition_key("dt", "{value}"),
                    partition_key("region", "region={value}"),
                ]
            )
        )

        keys = present(config.defaults.partition_keys)
        assert [(key.name, key.segment, key.pattern) for key in keys] == [
            ("dt", "{value}", None),
            ("region", "region={value}", None),
        ]

    @given(segment_affixes, segment_affixes)
    def test_accepts_any_segment_with_one_value_placeholder(
        self, before: str, after: str
    ) -> None:
        segment = f"{before}{{value}}{after}"

        config = parse(
            document_with_defaults(partitionKeys=[partition_key("dt", segment)])
        )

        assert present(config.defaults.partition_keys)[0].segment == segment

    def test_records_column_types_as_written(self) -> None:
        config = parse(
            document_with_table(
                columns=[
                    column("Id", "INTEGER"),
                    column(
                        "payload", "array<struct<a:int,b:map<string,decimal(10,2)>>>"
                    ),
                    column("amount", "decimal"),
                ]
            )
        )

        assert [
            (item.name, item.type) for item in present(config.tables[0].columns)
        ] == [
            ("Id", "INTEGER"),
            ("payload", "array<struct<a:int,b:map<string,decimal(10,2)>>>"),
            ("amount", "decimal"),
        ]

    def test_accepts_baseline_columns_for_parquet_and_json_tables(self) -> None:
        config = parse(
            document_with_tables(
                table(columns=[column("id", "bigint")]),
                json_table(columns=[column("id", "bigint")]),
            )
        )

        assert [len(present(item.columns)) for item in config.tables] == [1, 1]

    def test_records_exclude_globs_as_written(self) -> None:
        config = parse(document_with_table(exclude=["**/*.tmp", "_staging/**"]))

        assert config.tables[0].exclude == ("**/*.tmp", "_staging/**")

    @pytest.mark.parametrize(
        "location",
        [
            "s3://example-lake/lake/",
            "s3://example-lake/lake/inventory/year=2026/",
            "s3://example.lake-1/lake/",
            "s3://abc/x/",
            f"s3://{'b' * 63}/x/",
        ],
    )
    def test_accepts_well_formed_locations(self, location: str) -> None:
        config = parse(document_with_table(location=location))

        assert config.tables[0].location == location

    @given(bucket_names, location_segments)
    def test_accepts_any_bucket_and_non_empty_prefix_that_ends_with_a_slash(
        self, bucket: str, segments: list[str]
    ) -> None:
        location = location_of(bucket, segments)

        config = parse(document_with_table(location=location))

        assert config.tables[0].location == location

    @pytest.mark.parametrize(
        "name_and_database",
        ["a", "a" * 255, "0_9", "lake_2026"],
    )
    def test_accepts_boundary_names_and_databases(self, name_and_database: str) -> None:
        config = parse(
            document(
                defaults=defaults(database=name_and_database),
                tables=[table(name=name_and_database, database=name_and_database)],
            )
        )

        assert config.defaults.database == name_and_database
        assert config.tables[0].name == name_and_database
        assert config.tables[0].database == name_and_database

    @pytest.mark.parametrize("deployment", ["ab", "a-", "0-9", "a" * 63])
    def test_accepts_boundary_deployments(self, deployment: str) -> None:
        config = parse(document(deployment=deployment))

        assert config.deployment == deployment

    @given(deployment_names)
    def test_accepts_every_deployment_matching_the_documented_pattern(
        self, deployment: str
    ) -> None:
        assert parse(document(deployment=deployment)).deployment == deployment

    @given(identifier_names)
    def test_accepts_every_database_and_table_name_matching_the_documented_pattern(
        self, identifier: str
    ) -> None:
        config = parse(
            document(
                defaults=defaults(database=identifier),
                tables=[table(name=identifier)],
            )
        )

        assert config.defaults.database == identifier
        assert config.tables[0].name == identifier


class TestParsedCompatibility:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_leaves_compatibility_unset_when_omitted(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        config = parse(build())

        assert settings_in(config, scope).compatibility is None

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_accepts_an_empty_compatibility_object_as_readers_omitted(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        config = parse(build(compatibility={}))

        assert present(settings_in(config, scope).compatibility).readers is None

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("reader", READER_NAMES)
    def test_accepts_each_reader_on_its_own(
        self, build: Callable[..., dict[str, object]], scope: str, reader: str
    ) -> None:
        config = parse(build(compatibility={"readers": [reader]}))

        readers = present(present(settings_in(config, scope).compatibility).readers)
        assert tuple(readers) == (reader,)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_accepts_every_named_reader_together(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        config = parse(build(compatibility={"readers": list(NAMED_READER_NAMES)}))

        readers = present(present(settings_in(config, scope).compatibility).readers)
        assert isinstance(readers, tuple)
        assert set(readers) == set(NAMED_READER_NAMES)
        assert len(readers) == len(NAMED_READER_NAMES)

    def test_parses_compatibility_at_defaults_and_table_independently(self) -> None:
        config = parse(
            document(
                defaults=defaults(compatibility={"readers": ["athena-v3"]}),
                tables=[
                    table(compatibility={"readers": ["spark-4", "hive-3"]}),
                    table_at("customers", LAKE + "customers/"),
                ],
            )
        )

        defaults_readers = present(present(config.defaults.compatibility).readers)
        inventory_readers = present(present(config.tables[0].compatibility).readers)
        assert set(defaults_readers) == {"athena-v3"}
        assert set(inventory_readers) == {"spark-4", "hive-3"}
        assert config.tables[1].compatibility is None


class TestParsedFormats:
    def test_applies_csv_defaults(self) -> None:
        config = parse(document_with_tables(csv_table(format={"type": "csv"})))
        csv_format = config.tables[0].format

        assert isinstance(csv_format, CsvFormatConfig)
        assert csv_format.type == "csv"
        assert csv_format.delimiter == ","
        assert csv_format.header_lines == 1
        assert csv_format.quote_char is None
        assert csv_format.compression == "none"

    def test_parses_every_csv_option(self) -> None:
        config = parse(
            document_with_tables(
                csv_table(
                    format={
                        "type": "csv",
                        "delimiter": "\t",
                        "headerLines": 0,
                        "quoteChar": '"',
                        "compression": "gzip",
                    }
                )
            )
        )
        csv_format = config.tables[0].format

        assert isinstance(csv_format, CsvFormatConfig)
        assert csv_format.delimiter == "\t"
        assert csv_format.header_lines == 0
        assert csv_format.quote_char == '"'
        assert csv_format.compression == "gzip"

    def test_accepts_a_null_quote_character(self) -> None:
        config = parse(
            document_with_tables(csv_table(format={"type": "csv", "quoteChar": None}))
        )

        assert isinstance(config.tables[0].format, CsvFormatConfig)
        assert config.tables[0].format.quote_char is None

    @pytest.mark.parametrize("compression", ["none", "gzip"])
    def test_parses_compression_for_csv_and_json(self, compression: str) -> None:
        config = parse(
            document_with_tables(
                csv_table(format={"type": "csv", "compression": compression}),
                json_table(format={"type": "json", "compression": compression}),
            )
        )
        csv_format, json_format = (item.format for item in config.tables)

        assert isinstance(csv_format, CsvFormatConfig)
        assert isinstance(json_format, JsonFormatConfig)
        assert csv_format.compression == compression
        assert json_format.compression == compression

    def test_applies_json_compression_default(self) -> None:
        config = parse(document_with_tables(json_table()))
        json_format = config.tables[0].format

        assert isinstance(json_format, JsonFormatConfig)
        assert json_format.type == "json"
        assert json_format.compression == "none"

    def test_parses_parquet_without_options(self) -> None:
        config = parse(document())
        parquet_format = config.tables[0].format

        assert isinstance(parquet_format, ParquetFormatConfig)
        assert parquet_format.type == "parquet"

    @pytest.mark.parametrize("header_lines", [0, 1])
    def test_accepts_zero_or_one_header_line(self, header_lines: int) -> None:
        config = parse(
            document_with_tables(
                csv_table(format={"type": "csv", "headerLines": header_lines})
            )
        )

        assert isinstance(config.tables[0].format, CsvFormatConfig)
        assert config.tables[0].format.header_lines == header_lines

    @given(inline_characters)
    def test_accepts_any_single_character_delimiter_except_line_breaks(
        self, delimiter: str
    ) -> None:
        config = parse(
            document_with_tables(
                csv_table(format={"type": "csv", "delimiter": delimiter})
            )
        )

        assert isinstance(config.tables[0].format, CsvFormatConfig)
        assert config.tables[0].format.delimiter == delimiter

    @given(inline_characters, inline_characters)
    def test_accepts_a_quote_character_that_differs_from_the_delimiter(
        self, delimiter: str, quote_char: str
    ) -> None:
        assume(delimiter != quote_char)

        config = parse(
            document_with_tables(
                csv_table(
                    format={
                        "type": "csv",
                        "delimiter": delimiter,
                        "quoteChar": quote_char,
                    }
                )
            )
        )

        assert isinstance(config.tables[0].format, CsvFormatConfig)
        assert config.tables[0].format.quote_char == quote_char


class TestParsedSinks:
    def test_defaults_to_one_log_sink_without_a_filter_when_sinks_are_omitted(
        self,
    ) -> None:
        sinks = parse(document()).sinks

        assert sinks == (LogSinkConfig(type="log"),)
        assert isinstance(sinks[0], LogSinkConfig)
        assert sinks[0].filter is None

    def test_treats_an_empty_sinks_list_as_an_explicit_opt_out(self) -> None:
        assert parse(document(sinks=[])).sinks == ()

    @pytest.mark.parametrize(
        ("sinks", "expected_types"),
        [
            pytest.param([bus_sink()], [EventBridgeSinkConfig], id="eventbridge-only"),
            pytest.param(
                [log_sink(filter={"modes": ["shadow"]})],
                [LogSinkConfig],
                id="filtered-log",
            ),
            pytest.param(
                [bus_sink(), bus_sink(busName="other")],
                [EventBridgeSinkConfig, EventBridgeSinkConfig],
                id="two-eventbridge",
            ),
        ],
    )
    def test_adds_no_default_log_sink_to_explicit_sinks(
        self, sinks: list[dict[str, object]], expected_types: list[type]
    ) -> None:
        config = parse(document(sinks=sinks))

        assert [type(sink) for sink in config.sinks] == expected_types

    def test_keeps_sinks_in_document_order(self) -> None:
        config = parse(
            document(sinks=[bus_sink(busName="first"), log_sink(), bus_sink()])
        )

        assert [type(sink) for sink in config.sinks] == [
            EventBridgeSinkConfig,
            LogSinkConfig,
            EventBridgeSinkConfig,
        ]

    def test_leaves_sink_filters_unset_when_omitted(self) -> None:
        log, eventbridge = parse(document(sinks=[log_sink(), bus_sink()])).sinks

        assert isinstance(log, LogSinkConfig)
        assert isinstance(eventbridge, EventBridgeSinkConfig)
        assert log.filter is None
        assert eventbridge.filter is None

    def test_accepts_the_default_bus_placeholder(self) -> None:
        sink = parse(document(sinks=[bus_sink(busName="$default-bus")])).sinks[0]

        assert isinstance(sink, EventBridgeSinkConfig)
        assert sink.bus_name == "$default-bus"

    def test_treats_omitted_filter_lists_as_unset(self) -> None:
        sinks = parse(
            document(
                sinks=[
                    log_sink(filter={}),
                    bus_sink(filter={"events": ["PartitionAvailable"]}),
                    log_sink(filter={"origins": ["reconcile"]}),
                    log_sink(filter={"modes": ["shadow"]}),
                ]
            )
        ).sinks
        filters = [present(sink.filter) for sink in sinks]

        assert [(item.events, item.origins, item.modes) for item in filters] == [
            (None, None, None),
            (("PartitionAvailable",), None, None),
            (None, ("reconcile",), None),
            (None, None, ("shadow",)),
        ]

    @pytest.mark.parametrize("event_name", EVENT_NAMES)
    def test_accepts_every_domain_event_name_in_a_filter(self, event_name: str) -> None:
        sink = parse(document(sinks=[log_sink(filter={"events": [event_name]})])).sinks[
            0
        ]

        assert present(sink.filter).events == (event_name,)

    @pytest.mark.parametrize("origin", ORIGIN_NAMES)
    def test_accepts_every_origin_in_a_filter(self, origin: str) -> None:
        sink = parse(document(sinks=[log_sink(filter={"origins": [origin]})])).sinks[0]

        assert present(sink.filter).origins == (origin,)

    @pytest.mark.parametrize("mode", ["active", "shadow"])
    def test_accepts_every_mode_in_a_filter(self, mode: str) -> None:
        sink = parse(document(sinks=[log_sink(filter={"modes": [mode]})])).sinks[0]

        assert present(sink.filter).modes == (mode,)

    def test_accepts_all_event_names_together(self) -> None:
        sink = parse(
            document(sinks=[log_sink(filter={"events": list(EVENT_NAMES)})])
        ).sinks[0]

        assert present(sink.filter).events == EVENT_NAMES


class TestDocumentProblems:
    @pytest.mark.parametrize(
        "text",
        ["", "{not json", '{"version": 1,}', "[1, 2", "version: 1"],
    )
    def test_reports_invalid_json_at_the_document(self, text: str) -> None:
        problems = problems_in_text(text)

        assert paths_of(problems) == ["document"]
        assert matches(problems[0].message, "json")

    @pytest.mark.parametrize("text", ["[]", '"text"', "42", "null", "true"])
    def test_reports_a_top_level_that_is_not_an_object_at_the_document(
        self, text: str
    ) -> None:
        problems = problems_in_text(text)

        assert paths_of(problems) == ["document"]
        assert matches(problems[0].message, NOT_OBJECT)

    @pytest.mark.parametrize("key", ["version", "deployment", "defaults", "tables"])
    def test_reports_each_missing_top_level_key(self, key: str) -> None:
        problems = problems_for(without(document(), key))

        assert paths_of(problems) == [key]
        assert matches(problems[0].message, REQUIRED)

    @pytest.mark.parametrize(
        ("content", "path"),
        [
            pytest.param(
                document(defaults={}), "defaults.database", id="defaults-database"
            ),
            pytest.param(
                document(tables=[without(table(), "name")]),
                "tables[0].name",
                id="table-name",
            ),
            pytest.param(
                document(tables=[table(), without(table(), "location")]),
                "tables[1].location",
                id="second-table-location",
            ),
            pytest.param(
                document(tables=[without(table(), "format")]),
                "tables[0].format",
                id="table-format",
            ),
            pytest.param(
                document(sinks=[bus_sink(), without(bus_sink(), "busName")]),
                "sinks[1].busName",
                id="second-sink-bus-name",
            ),
            pytest.param(
                document_with_table(columns=[{"type": "string"}]),
                "tables[0].columns[0].name",
                id="column-name",
            ),
            pytest.param(
                document_with_table(columns=[{"name": "id"}]),
                "tables[0].columns[0].type",
                id="column-type",
            ),
            pytest.param(
                document_with_defaults(partitionKeys=[{"segment": "{value}"}]),
                "defaults.partitionKeys[0].name",
                id="partition-key-name",
            ),
            pytest.param(
                document_with_defaults(partitionKeys=[{"name": "dt"}]),
                "defaults.partitionKeys[0].segment",
                id="partition-key-segment",
            ),
            pytest.param(
                document_with_defaults(partitionIndex={}),
                "defaults.partitionIndex.name",
                id="partition-index-name",
            ),
        ],
    )
    def test_reports_each_missing_nested_required_field(
        self, content: dict[str, object], path: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, REQUIRED)

    def test_rejects_a_document_without_tables(self) -> None:
        problems = problems_for(document(tables=[]))

        assert paths_of(problems) == ["tables"]
        assert matches(problems[0].message, EMPTY)

    def test_reports_problems_in_the_correct_table_of_several(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(),
                table_at("rates", LAKE + "rates/", mode="passive"),
                table_at("customers", LAKE + "customers/"),
            )
        )

        assert paths_of(problems) == ["tables[1].mode"]


class TestUnknownKeyProblems:
    @pytest.mark.parametrize(
        ("content", "path"),
        [
            pytest.param(document(extras=1), "extras", id="document"),
            pytest.param(
                document_with_defaults(colour="red"), "defaults.colour", id="defaults"
            ),
            pytest.param(
                document_with_table(colour="red"), "tables[0].colour", id="table"
            ),
            pytest.param(
                document_with_table(format={"type": "parquet", "level": 1}),
                "tables[0].format.level",
                id="parquet-format",
            ),
            pytest.param(
                document_with_table(format={"type": "json", "delimiter": ","}),
                "tables[0].format.delimiter",
                id="json-format",
            ),
            pytest.param(
                document_with_tables(
                    csv_table(format={"type": "csv", "escapeChar": "\\"})
                ),
                "tables[0].format.escapeChar",
                id="csv-format",
            ),
            pytest.param(
                document_with_defaults(partitionIndex={"name": "x", "unique": True}),
                "defaults.partitionIndex.unique",
                id="partition-index",
            ),
            pytest.param(
                document_with_defaults(evolution={"strategy": "fast"}),
                "defaults.evolution.strategy",
                id="evolution",
            ),
            pytest.param(
                document_with_defaults(inspection={"tailBytes": 8}),
                "defaults.inspection.tailBytes",
                id="inspection",
            ),
            pytest.param(
                document_with_table(reconcile={"lookback": 8}),
                "tables[0].reconcile.lookback",
                id="reconcile",
            ),
            pytest.param(
                document_with_defaults(
                    partitionKeys=[partition_key("dt", "{value}", regex="x")]
                ),
                "defaults.partitionKeys[0].regex",
                id="partition-key",
            ),
            pytest.param(
                document_with_table(columns=[{**column("id", "int"), "comment": "x"}]),
                "tables[0].columns[0].comment",
                id="column",
            ),
            pytest.param(
                document(sinks=[log_sink(retries=3)]), "sinks[0].retries", id="log-sink"
            ),
            pytest.param(
                document(sinks=[log_sink(), bus_sink(region="x")]),
                "sinks[1].region",
                id="eventbridge-sink",
            ),
            pytest.param(
                document(sinks=[log_sink(filter={"types": []})]),
                "sinks[0].filter.types",
                id="sink-filter",
            ),
        ],
    )
    def test_rejects_unknown_keys_anywhere(
        self, content: dict[str, object], path: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, UNKNOWN_KEY)

    @pytest.mark.parametrize(
        ("content", "path"),
        [
            pytest.param(
                document_with_defaults(removal_grace_seconds=1800),
                "defaults.removal_grace_seconds",
                id="removal-grace-seconds",
            ),
            pytest.param(
                document_with_defaults(partition_keys=[]),
                "defaults.partition_keys",
                id="defaults-partition-keys",
            ),
            pytest.param(
                document_with_table(partition_keys=[]),
                "tables[0].partition_keys",
                id="table-partition-keys",
            ),
            pytest.param(
                document_with_defaults(partition_index={"name": "x"}),
                "defaults.partition_index",
                id="partition-index",
            ),
            pytest.param(
                document_with_defaults(inspection={"parquet_tail_bytes": 8}),
                "defaults.inspection.parquet_tail_bytes",
                id="parquet-tail-bytes",
            ),
            pytest.param(
                document_with_defaults(inspection={"text_head_bytes": 8}),
                "defaults.inspection.text_head_bytes",
                id="text-head-bytes",
            ),
            pytest.param(
                document_with_defaults(inspection={"exact_count_max_bytes": 8}),
                "defaults.inspection.exact_count_max_bytes",
                id="exact-count-max-bytes",
            ),
            pytest.param(
                document_with_table(reconcile={"lookback_hours": 8}),
                "tables[0].reconcile.lookback_hours",
                id="lookback-hours",
            ),
            pytest.param(
                document_with_tables(
                    csv_table(format={"type": "csv", "header_lines": 0})
                ),
                "tables[0].format.header_lines",
                id="header-lines",
            ),
            pytest.param(
                document_with_tables(
                    csv_table(format={"type": "csv", "quote_char": '"'})
                ),
                "tables[0].format.quote_char",
                id="quote-char",
            ),
        ],
    )
    def test_treats_snake_case_keys_as_unknown_keys(
        self, content: dict[str, object], path: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, UNKNOWN_KEY)

    def test_reports_snake_case_bus_name_as_unknown_and_missing(self) -> None:
        problems = problems_for(
            document(sinks=[{"type": "eventbridge", "bus_name": "crawlio-events"}])
        )

        assert paths_of(problems) == ["sinks[0].busName", "sinks[0].bus_name"]
        assert reported(problems, "sinks[0].busName", REQUIRED)
        assert reported(problems, "sinks[0].bus_name", UNKNOWN_KEY)


class TestStrictnessProblems:
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("1800", id="text"),
            pytest.param(1.5, id="fraction"),
            pytest.param(True, id="boolean"),
        ],
    )
    def test_does_not_coerce_integers(self, value: object) -> None:
        problems = problems_for(document_with_defaults(removalGraceSeconds=value))

        assert paths_of(problems) == ["defaults.removalGraceSeconds"]

    @pytest.mark.parametrize("value", ["1800", 1.5, True])
    def test_reports_the_integer_expectation_for_non_integers(
        self, value: object
    ) -> None:
        problems = problems_for(document_with_defaults(removalGraceSeconds=value))

        assert matches(problems[0].message, NOT_INTEGER)

    @pytest.mark.parametrize("value", ["true", "false", 1, 0, "yes"])
    def test_does_not_coerce_booleans(self, value: object) -> None:
        problems = problems_for(document_with_defaults(evolution={"bootstrap": value}))

        assert paths_of(problems) == ["defaults.evolution.bootstrap"]
        assert matches(problems[0].message, NOT_BOOLEAN)

    @pytest.mark.parametrize(
        ("content", "path"),
        [
            pytest.param(
                document_with_defaults(reconcile={"lookbackHours": "72"}),
                "defaults.reconcile.lookbackHours",
                id="lookback-hours-text",
            ),
            pytest.param(
                document_with_defaults(reconcile={"lookbackHours": 1.5}),
                "defaults.reconcile.lookbackHours",
                id="lookback-hours-fraction",
            ),
            pytest.param(
                document_with_table(inspection={"parquetTailBytes": "65536"}),
                "tables[0].inspection.parquetTailBytes",
                id="parquet-tail-bytes-text",
            ),
            pytest.param(
                document_with_table(inspection={"textHeadBytes": 64.5}),
                "tables[0].inspection.textHeadBytes",
                id="text-head-bytes-fraction",
            ),
            pytest.param(
                document_with_table(inspection={"exactCountMaxBytes": "8"}),
                "tables[0].inspection.exactCountMaxBytes",
                id="exact-count-max-bytes-text",
            ),
            pytest.param(
                document_with_tables(
                    csv_table(format={"type": "csv", "headerLines": "1"})
                ),
                "tables[0].format.headerLines",
                id="header-lines-text",
            ),
        ],
    )
    def test_does_not_coerce_other_numbers(
        self, content: dict[str, object], path: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]

    @pytest.mark.parametrize(
        ("content", "path"),
        [
            pytest.param(document(version="1"), "version", id="version-text"),
            pytest.param(document(deployment=5), "deployment", id="deployment"),
            pytest.param(
                document_with_defaults(database=5), "defaults.database", id="database"
            ),
            pytest.param(
                document_with_table(name=5), "tables[0].name", id="table-name"
            ),
            pytest.param(
                document_with_table(location=5), "tables[0].location", id="location"
            ),
            pytest.param(
                document_with_defaults(timezone=5), "defaults.timezone", id="timezone"
            ),
            pytest.param(
                document_with_defaults(partitionIndex={"name": 5}),
                "defaults.partitionIndex.name",
                id="partition-index-name",
            ),
            pytest.param(
                document(sinks=[bus_sink(busName=5)]),
                "sinks[0].busName",
                id="bus-name",
            ),
            pytest.param(
                document_with_tables(csv_table(format={"type": "csv", "delimiter": 1})),
                "tables[0].format.delimiter",
                id="delimiter",
            ),
            pytest.param(
                document_with_table(exclude=[5]), "tables[0].exclude[0]", id="exclude"
            ),
            pytest.param(
                document_with_table(columns=[{"name": "id", "type": 5}]),
                "tables[0].columns[0].type",
                id="column-type",
            ),
        ],
    )
    def test_does_not_coerce_text(self, content: dict[str, object], path: str) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]


class TestIdentifierProblems:
    @pytest.mark.parametrize(
        "version",
        [
            pytest.param(2, id="two"),
            pytest.param(0, id="zero"),
            pytest.param("1", id="text"),
            pytest.param(None, id="null"),
        ],
    )
    def test_rejects_any_version_other_than_one(self, version: object) -> None:
        problems = problems_for(document(version=version))

        assert paths_of(problems) == ["version"]

    def test_names_the_supported_version_in_the_message(self) -> None:
        problems = problems_for(document(version=2))

        assert matches(problems[0].message, r"\b1\b")

    @pytest.mark.parametrize(
        "deployment",
        [
            pytest.param("Example-Dev", id="uppercase"),
            pytest.param("-example", id="leading-hyphen"),
            pytest.param("e", id="single-character"),
            pytest.param("", id="empty"),
            pytest.param("e" * 64, id="too-long"),
            pytest.param("example_dev", id="underscore"),
            pytest.param("example dev", id="space"),
            pytest.param("example-dev\n", id="trailing-newline"),
        ],
    )
    def test_rejects_deployments_outside_the_documented_pattern(
        self, deployment: str
    ) -> None:
        problems = problems_for(document(deployment=deployment))

        assert paths_of(problems) == ["deployment"]
        assert matches(problems[0].message, PATTERN_MISMATCH)

    @given(
        st.text().filter(lambda text: re.fullmatch(DEPLOYMENT_PATTERN, text) is None)
    )
    def test_rejects_every_deployment_not_matching_the_documented_pattern(
        self, deployment: str
    ) -> None:
        problems = problems_for(document(deployment=deployment))

        assert paths_of(problems) == ["deployment"]

    @pytest.mark.parametrize(
        "identifier",
        [
            pytest.param("Example_Lake", id="uppercase"),
            pytest.param("example-lake", id="hyphen"),
            pytest.param("example lake", id="space"),
            pytest.param("", id="empty"),
            pytest.param("d" * 256, id="too-long"),
            pytest.param("example.lake", id="dot"),
            pytest.param("example_lake\n", id="trailing-newline"),
        ],
    )
    def test_rejects_database_names_outside_the_documented_pattern(
        self, identifier: str
    ) -> None:
        defaults_problems = problems_for(document_with_defaults(database=identifier))
        table_problems = problems_for(document_with_table(database=identifier))

        assert paths_of(defaults_problems) == ["defaults.database"]
        assert paths_of(table_problems) == ["tables[0].database"]
        assert matches(defaults_problems[0].message, PATTERN_MISMATCH)
        assert matches(table_problems[0].message, PATTERN_MISMATCH)

    @pytest.mark.parametrize(
        "identifier",
        [
            pytest.param("Inventory", id="uppercase"),
            pytest.param("orders-v2", id="hyphen"),
            pytest.param("orders v2", id="space"),
            pytest.param("", id="empty"),
            pytest.param("n" * 256, id="too-long"),
            pytest.param("orders\n", id="trailing-newline"),
        ],
    )
    def test_rejects_table_names_outside_the_documented_pattern(
        self, identifier: str
    ) -> None:
        problems = problems_for(document_with_table(name=identifier))

        assert paths_of(problems) == ["tables[0].name"]
        assert matches(problems[0].message, PATTERN_MISMATCH)

    @given(
        st.text().filter(lambda text: re.fullmatch(IDENTIFIER_PATTERN, text) is None)
    )
    def test_rejects_every_name_not_matching_the_documented_pattern(
        self, identifier: str
    ) -> None:
        database_problems = problems_for(document_with_defaults(database=identifier))
        name_problems = problems_for(document_with_table(name=identifier))

        assert paths_of(database_problems) == ["defaults.database"]
        assert paths_of(name_problems) == ["tables[0].name"]


class TestSharedSettingProblems:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(
        ("changes", "relative_path", "pattern"),
        [
            pytest.param({"mode": "passive"}, "mode", r"active|shadow", id="mode"),
            pytest.param({"mode": "Active"}, "mode", r"active|shadow", id="mode-case"),
            pytest.param(
                {"timezone": "Mars/Olympus"}, "timezone", r"zone", id="unknown-zone"
            ),
            pytest.param(
                {"timezone": "America"}, "timezone", r"zone", id="zone-directory"
            ),
            pytest.param({"timezone": ""}, "timezone", r"zone", id="empty-zone"),
            pytest.param(
                {"timezone": "../etc/passwd"}, "timezone", r"zone", id="zone-traversal"
            ),
            pytest.param({"timezone": "UTC "}, "timezone", r"zone", id="zone-space"),
            pytest.param(
                {"removalGraceSeconds": -1},
                "removalGraceSeconds",
                TOO_SMALL,
                id="negative-removal-grace",
            ),
            pytest.param(
                {"partitionIndex": {"name": ""}},
                "partitionIndex.name",
                EMPTY,
                id="empty-partition-index-name",
            ),
            pytest.param(
                {"inspection": {"parquetTailBytes": 7}},
                "inspection.parquetTailBytes",
                TOO_SMALL,
                id="parquet-tail-below-trailer",
            ),
            pytest.param(
                {"inspection": {"parquetTailBytes": -1}},
                "inspection.parquetTailBytes",
                TOO_SMALL,
                id="parquet-tail-negative",
            ),
            pytest.param(
                {"inspection": {"textHeadBytes": 0}},
                "inspection.textHeadBytes",
                TOO_SMALL,
                id="text-head-zero",
            ),
            pytest.param(
                {"inspection": {"exactCountMaxBytes": -1}},
                "inspection.exactCountMaxBytes",
                TOO_SMALL,
                id="exact-count-negative",
            ),
            pytest.param(
                {"inspection": {"exactCountMaxBytes": 0}},
                "inspection.exactCountMaxBytes",
                TOO_SMALL,
                id="exact-count-zero",
            ),
            pytest.param(
                {"reconcile": {"lookbackHours": 0}},
                "reconcile.lookbackHours",
                TOO_SMALL,
                id="lookback-zero",
            ),
            pytest.param(
                {"reconcile": {"lookbackHours": -72}},
                "reconcile.lookbackHours",
                TOO_SMALL,
                id="lookback-negative",
            ),
        ],
    )
    def test_rejects_invalid_shared_settings_in_defaults_and_tables(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        changes: dict[str, object],
        relative_path: str,
        pattern: str,
    ) -> None:
        problems = problems_for(build(**changes))

        assert paths_of(problems) == [f"{scope}.{relative_path}"]
        assert matches(problems[0].message, pattern)

    def test_reports_the_bad_time_zone_instead_of_raising_a_lookup_error(
        self,
    ) -> None:
        problems = problems_for(document_with_table(timezone="Mars/Olympus"))

        assert isinstance(problems[0], ConfigProblem)
        assert problems[0].path == "tables[0].timezone"


class TestPartitionKeyProblems:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(
        ("key", "relative_path", "pattern"),
        [
            pytest.param(
                partition_key("Year", "year={value}"),
                "name",
                PATTERN_MISMATCH,
                id="uppercase-name",
            ),
            pytest.param(
                partition_key("", "{value}"), "name", PATTERN_MISMATCH, id="empty-name"
            ),
            pytest.param(
                partition_key("year-month", "{value}"),
                "name",
                PATTERN_MISMATCH,
                id="hyphenated-name",
            ),
            pytest.param(
                partition_key("n" * 256, "{value}"),
                "name",
                PATTERN_MISMATCH,
                id="long-name",
            ),
            pytest.param(
                partition_key("year", "year="),
                "segment",
                r"exactly once|\{value\}",
                id="segment-without-placeholder",
            ),
            pytest.param(
                partition_key("year", ""),
                "segment",
                r"exactly once|\{value\}",
                id="empty-segment",
            ),
            pytest.param(
                partition_key("year", "{value}-{value}"),
                "segment",
                r"exactly once|\{value\}",
                id="segment-with-two-placeholders",
            ),
            pytest.param(
                partition_key("year", "x/{value}"),
                "segment",
                r"path segment|/",
                id="segment-spanning-directories",
            ),
            pytest.param(
                partition_key("year", "year={value}", pattern="("),
                "pattern",
                r"invalid|pattern|regular expression",
                id="unbalanced-pattern",
            ),
            pytest.param(
                partition_key("year", "year={value}", pattern="[a-"),
                "pattern",
                r"invalid|pattern|regular expression",
                id="unterminated-class-pattern",
            ),
            pytest.param(
                partition_key("year", "year={value}", pattern=5),
                "pattern",
                NOT_STRING,
                id="numeric-pattern",
            ),
        ],
    )
    def test_rejects_invalid_partition_keys_in_defaults_and_tables(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        key: dict[str, object],
        relative_path: str,
        pattern: str,
    ) -> None:
        valid_first_key = partition_key("first", "first={value}")

        problems = problems_for(build(partitionKeys=[valid_first_key, key]))

        assert paths_of(problems) == [f"{scope}.partitionKeys[1].{relative_path}"]
        assert matches(problems[0].message, pattern)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_reports_every_invalid_partition_key(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        problems = problems_for(
            build(
                partitionKeys=[
                    partition_key("Bad", "bad={value}"),
                    partition_key("ok", "ok={value}"),
                    partition_key("worse", "worse="),
                ]
            )
        )

        assert paths_of(problems) == [
            f"{scope}.partitionKeys[0].name",
            f"{scope}.partitionKeys[2].segment",
        ]

    @given(
        st.text(alphabet="abc/={}", max_size=12).filter(
            lambda text: text.count("{value}") != 1
        )
    )
    def test_rejects_every_segment_without_exactly_one_placeholder(
        self, segment: str
    ) -> None:
        problems = problems_for(
            document_with_defaults(partitionKeys=[partition_key("dt", segment)])
        )

        assert paths_of(problems) == ["defaults.partitionKeys[0].segment"]


class TestEvolutionProblems:
    @pytest.mark.parametrize(("build", "prefix"), EVOLUTION_SCOPES)
    @pytest.mark.parametrize(
        "preset", ["freeform", "Manual", "AUTO", "Strict", "", "locked"]
    )
    def test_rejects_unknown_presets(
        self,
        build: Callable[[dict[str, object]], dict[str, object]],
        prefix: str,
        preset: str,
    ) -> None:
        problems = problems_for(build({"preset": preset}))

        assert paths_of(problems) == [f"{prefix}.preset"]
        assert all(matches(problems[0].message, name) for name in EVOLUTION_PRESETS)

    @pytest.mark.parametrize(("build", "prefix"), EVOLUTION_SCOPES)
    @pytest.mark.parametrize(
        "change_kind", ["columnRemoved", "column_added", "ColumnAdded", ""]
    )
    def test_rejects_unknown_override_keys_at_the_key(
        self,
        build: Callable[[dict[str, object]], dict[str, object]],
        prefix: str,
        change_kind: str,
    ) -> None:
        problems = problems_for(build({"overrides": {change_kind: "ignore"}}))

        assert paths_of(problems) == [f"{prefix}.overrides.{change_kind}"]
        assert matches(problems[0].message, r"columnAdded|change kind|unknown")

    @pytest.mark.parametrize(("build", "prefix"), EVOLUTION_SCOPES)
    @pytest.mark.parametrize("action", ["delete", "APPLY", "", 5])
    def test_rejects_unknown_override_actions_at_the_key(
        self,
        build: Callable[[dict[str, object]], dict[str, object]],
        prefix: str,
        action: object,
    ) -> None:
        problems = problems_for(build({"overrides": {"columnMissing": action}}))

        assert paths_of(problems) == [f"{prefix}.overrides.columnMissing"]
        assert matches(problems[0].message, r"apply|propose|quarantine|ignore|action")

    @pytest.mark.parametrize(("build", "prefix"), EVOLUTION_SCOPES)
    @pytest.mark.parametrize("change_kind", NON_ADDITIVE_CHANGE_KINDS)
    def test_rejects_apply_for_changes_that_are_not_additive(
        self,
        build: Callable[[dict[str, object]], dict[str, object]],
        prefix: str,
        change_kind: str,
    ) -> None:
        problems = problems_for(build({"overrides": {change_kind: "apply"}}))

        assert paths_of(problems) == [f"{prefix}.overrides.{change_kind}"]
        assert matches(problems[0].message, r"apply")

    @pytest.mark.parametrize(("build", "prefix"), EVOLUTION_SCOPES)
    def test_reports_every_override_that_applies_a_non_additive_change(
        self,
        build: Callable[[dict[str, object]], dict[str, object]],
        prefix: str,
    ) -> None:
        problems = problems_for(
            build(
                {
                    "overrides": {
                        "typeConflict": "apply",
                        "columnAdded": "apply",
                        "positionMismatch": "apply",
                        "fieldMissing": "ignore",
                    }
                }
            )
        )

        assert paths_of(problems) == [
            f"{prefix}.overrides.positionMismatch",
            f"{prefix}.overrides.typeConflict",
        ]

    @pytest.mark.parametrize(("build", "prefix"), EVOLUTION_SCOPES)
    def test_rejects_overrides_that_are_not_an_object(
        self,
        build: Callable[[dict[str, object]], dict[str, object]],
        prefix: str,
    ) -> None:
        problems = problems_for(build({"overrides": ["columnAdded"]}))

        assert paths_of(problems) == [f"{prefix}.overrides"]
        assert matches(problems[0].message, NOT_OBJECT)

    @pytest.mark.parametrize("change_kind", ADDITIVE_CHANGE_KINDS)
    def test_accepts_apply_for_additive_changes(self, change_kind: str) -> None:
        config = parse(
            document_with_defaults(evolution={"overrides": {change_kind: "apply"}})
        )

        assert present(config.defaults.evolution).overrides == {change_kind: "apply"}

    @pytest.mark.parametrize("action", ["propose", "quarantine", "ignore"])
    def test_accepts_every_other_action_for_every_change_kind(
        self, action: str
    ) -> None:
        overrides = {change_kind: action for change_kind in CHANGE_KINDS}

        config = parse(document_with_table(evolution={"overrides": overrides}))

        assert present(config.tables[0].evolution).overrides == overrides


class TestCompatibilityProblems:
    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize("key", ["engine", "reader", "Readers", "readers_"])
    def test_rejects_unknown_keys_at_the_key(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        key: str,
    ) -> None:
        problems = problems_for(build({key: ["athena-v3"]}))

        assert paths_of(problems) == [f"{prefix}.{key}"]
        assert matches(problems[0].message, UNKNOWN_KEY)

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    def test_rejects_an_empty_readers_list_at_the_list(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
    ) -> None:
        problems = problems_for(build({"readers": []}))

        assert paths_of(problems) == [f"{prefix}.readers"]
        assert matches(problems[0].message, r"at least 1")

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize(
        ("readers", "duplicate"),
        [
            pytest.param(["spark-4", "spark-4"], "spark-4", id="adjacent"),
            pytest.param(
                ["athena-v3", "spark-4", "athena-v3"], "athena-v3", id="separated"
            ),
            pytest.param(["unknown", "unknown"], "unknown", id="unknown-twice"),
        ],
    )
    def test_rejects_a_duplicate_reader_once_at_the_list_naming_the_value(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        readers: list[str],
        duplicate: str,
    ) -> None:
        problems = problems_for(build({"readers": readers}))

        assert paths_of(problems) == [f"{prefix}.readers"]
        assert matches(problems[0].message, DUPLICATE)
        assert duplicate in problems[0].message

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize(
        "reader", ["flink", "Athena-V3", "ATHENA-V3", "athena_v3", "spark", "", " "]
    )
    def test_rejects_an_unknown_reader_at_its_index_naming_the_readers(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        reader: str,
    ) -> None:
        problems = problems_for(build({"readers": ["athena-v3", reader]}))

        assert paths_of(problems) == [f"{prefix}.readers[1]"]
        assert all(matches(problems[0].message, name) for name in READER_NAMES)

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize("reader", [5, True, None, ["athena-v3"], {"name": "x"}])
    def test_rejects_a_reader_that_is_not_text_at_its_index(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        reader: object,
    ) -> None:
        problems = problems_for(build({"readers": [reader]}))

        assert paths_of(problems) == [f"{prefix}.readers[0]"]

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    def test_reports_every_unknown_reader_at_its_own_index(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
    ) -> None:
        problems = problems_for(
            build({"readers": ["flink", "athena-v3", "presto", "spark-4"]})
        )

        assert paths_of(problems) == [f"{prefix}.readers[0]", f"{prefix}.readers[2]"]

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize(
        "readers",
        [
            pytest.param(["unknown", "athena-v3"], id="unknown-first"),
            pytest.param(["athena-v3", "unknown"], id="unknown-last"),
            pytest.param(["spark-4", "unknown", "hive-3"], id="unknown-between"),
        ],
    )
    def test_rejects_unknown_combined_with_named_readers_once_at_the_list(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        readers: list[str],
    ) -> None:
        problems = problems_for(build({"readers": readers}))

        assert paths_of(problems) == [f"{prefix}.readers"]
        assert matches(problems[0].message, r"unknown")
        assert matches(problems[0].message, r"combined")

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize("readers", ["athena-v3", {"athena-v3": True}, 3])
    def test_rejects_readers_that_are_not_an_array(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        readers: object,
    ) -> None:
        problems = problems_for(build({"readers": readers}))

        assert paths_of(problems) == [f"{prefix}.readers"]
        assert matches(problems[0].message, NOT_ARRAY)

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @pytest.mark.parametrize("compatibility", [["athena-v3"], "athena-v3", 3, True])
    def test_rejects_compatibility_that_is_not_an_object(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        compatibility: object,
    ) -> None:
        problems = problems_for(build(compatibility))

        assert paths_of(problems) == [prefix]
        assert matches(problems[0].message, NOT_OBJECT)

    def test_reports_each_scope_with_a_bad_compatibility_separately(self) -> None:
        problems = problems_for(
            document(
                defaults=defaults(compatibility={"readers": ["spark-4", "spark-4"]}),
                tables=[
                    table(compatibility={"readers": []}),
                    table_at(
                        "customers",
                        LAKE + "customers/",
                        compatibility={"readers": ["unknown", "hive-3"]},
                    ),
                ],
            )
        )

        assert paths_of(problems) == [
            "defaults.compatibility.readers",
            "tables[0].compatibility.readers",
            "tables[1].compatibility.readers",
        ]

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @given(names=reader_name_lists)
    def test_accepts_exactly_the_reader_lists_that_form_a_reader_set(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        names: list[str],
    ) -> None:
        text = json.dumps(build({"readers": names}))

        error = config_error_of(text)

        assert (error is None) == forms_reader_set(names)
        if error is not None:
            assert all(
                problem.path.startswith(f"{prefix}.readers")
                for problem in error.problems
            )

    @pytest.mark.parametrize(("build", "prefix"), COMPATIBILITY_SCOPES)
    @given(compatibility=json_values)
    def test_fails_only_with_config_errors_for_any_compatibility_value(
        self,
        build: Callable[[object], dict[str, object]],
        prefix: str,
        compatibility: JsonValue,
    ) -> None:
        error = config_error_of(json.dumps(build(compatibility)))

        if error is None:
            return
        assert error.problems
        assert all(problem.path.startswith(prefix) for problem in error.problems)


class TestChangeKindNames:
    def test_documented_change_kinds_are_the_config_names_of_the_domain_kinds(
        self,
    ) -> None:
        assert set(CHANGE_KINDS) == {kind.config_name for kind in ChangeKind}

    def test_documented_additive_kinds_are_the_config_names_of_the_applicable_kinds(
        self,
    ) -> None:
        assert set(ADDITIVE_CHANGE_KINDS) == {
            kind.config_name for kind in APPLICABLE_KINDS
        }

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("kind", list(ChangeKind))
    def test_accepts_the_config_name_of_every_change_kind_as_an_override_key(
        self, build: Callable[..., dict[str, object]], scope: str, kind: ChangeKind
    ) -> None:
        config = parse(build(evolution={"overrides": {kind.config_name: "ignore"}}))

        evolution = present(settings_in(config, scope).evolution)
        assert evolution.overrides == {kind.config_name: "ignore"}

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("kind", list(ChangeKind))
    def test_rejects_the_snake_case_name_of_every_change_kind_as_an_override_key(
        self, build: Callable[..., dict[str, object]], scope: str, kind: ChangeKind
    ) -> None:
        problems = problems_for(build(evolution={"overrides": {kind.value: "ignore"}}))

        assert paths_of(problems) == [f"{scope}.evolution.overrides.{kind.value}"]


class TestFormatProblems:
    @pytest.mark.parametrize(
        ("content", "path", "pattern"),
        [
            pytest.param(
                document_with_table(format={"type": "xml"}),
                "tables[0].format",
                r"xml|tag|type",
                id="unknown-type",
            ),
            pytest.param(
                document_with_table(format={"type": "CSV"}),
                "tables[0].format",
                r"CSV|tag|type",
                id="type-case",
            ),
            pytest.param(
                document_with_table(format={}),
                "tables[0].format",
                r"type|tag|discriminator",
                id="missing-type",
            ),
            pytest.param(
                document_with_table(format="parquet"),
                "tables[0].format",
                NOT_OBJECT,
                id="format-as-text",
            ),
            pytest.param(
                document(
                    tables=[table(), table_at("rates", LAKE, format={"type": "orc"})]
                ),
                "tables[1].format",
                r"orc|tag|type",
                id="second-table",
            ),
            pytest.param(
                document_with_table(format={"type": "parquet", "compression": "gzip"}),
                "tables[0].format.compression",
                UNKNOWN_KEY,
                id="parquet-with-compression",
            ),
        ],
    )
    def test_rejects_unknown_or_malformed_formats(
        self, content: dict[str, object], path: str, pattern: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, pattern)

    @pytest.mark.parametrize(
        ("options", "field_name", "pattern"),
        [
            pytest.param(
                {"delimiter": ""},
                "delimiter",
                r"delimiter|character",
                id="empty-delimiter",
            ),
            pytest.param(
                {"delimiter": "ab"},
                "delimiter",
                r"delimiter|character",
                id="long-delimiter",
            ),
            pytest.param(
                {"delimiter": "\n"},
                "delimiter",
                r"delimiter|character",
                id="newline-delimiter",
            ),
            pytest.param(
                {"delimiter": "\r"},
                "delimiter",
                r"delimiter|character",
                id="carriage-return-delimiter",
            ),
            pytest.param(
                {"quoteChar": ""}, "quoteChar", r"quote|character", id="empty-quote"
            ),
            pytest.param(
                {"quoteChar": "''"}, "quoteChar", r"quote|character", id="long-quote"
            ),
            pytest.param(
                {"quoteChar": "\n"}, "quoteChar", r"quote|character", id="newline-quote"
            ),
            pytest.param(
                {"quoteChar": ","},
                "quoteChar",
                r"differ|delimiter|same|equal",
                id="quote-equals-default-delimiter",
            ),
            pytest.param(
                {"delimiter": "|", "quoteChar": "|"},
                "quoteChar",
                r"differ|delimiter|same|equal",
                id="quote-equals-delimiter",
            ),
            pytest.param(
                {"headerLines": 2},
                "headerLines",
                r"0 or 1|header|integer",
                id="two-header-lines",
            ),
            pytest.param(
                {"headerLines": -1},
                "headerLines",
                r"0 or 1|header|integer",
                id="negative-header-lines",
            ),
            pytest.param(
                {"headerLines": 0.5},
                "headerLines",
                r"0 or 1|header|integer",
                id="fractional-header-lines",
            ),
            pytest.param(
                {"compression": "zip"},
                "compression",
                r"none|gzip",
                id="unknown-compression",
            ),
            pytest.param(
                {"compression": "GZIP"},
                "compression",
                r"none|gzip",
                id="compression-case",
            ),
        ],
    )
    def test_rejects_invalid_csv_options(
        self, options: dict[str, object], field_name: str, pattern: str
    ) -> None:
        csv_options = {"type": "csv", **options}

        problems = problems_for(
            document_with_tables(table(), csv_table(format=csv_options))
        )

        assert paths_of(problems) == [f"tables[1].format.{field_name}"]
        assert matches(problems[0].message, pattern)

    @pytest.mark.parametrize("compression", ["zip", "bz2", "", "GZIP"])
    def test_rejects_unknown_json_compression(self, compression: str) -> None:
        problems = problems_for(
            document_with_tables(
                json_table(format={"type": "json", "compression": compression})
            )
        )

        assert paths_of(problems) == ["tables[0].format.compression"]
        assert matches(problems[0].message, r"none|gzip")

    @given(st.text(min_size=2, max_size=6))
    def test_rejects_every_delimiter_longer_than_one_character(
        self, delimiter: str
    ) -> None:
        problems = problems_for(
            document_with_tables(
                csv_table(format={"type": "csv", "delimiter": delimiter})
            )
        )

        assert paths_of(problems) == ["tables[0].format.delimiter"]

    @given(inline_characters)
    def test_rejects_a_quote_character_equal_to_the_delimiter(
        self, character: str
    ) -> None:
        problems = problems_for(
            document_with_tables(
                csv_table(
                    format={
                        "type": "csv",
                        "delimiter": character,
                        "quoteChar": character,
                    }
                )
            )
        )

        assert paths_of(problems) == ["tables[0].format.quoteChar"]


class TestColumnProblems:
    @pytest.mark.parametrize("name", ["", " ", "   ", "\t"])
    def test_rejects_blank_column_names(self, name: str) -> None:
        problems = problems_for(
            document_with_table(columns=[column("id", "int"), column(name, "int")])
        )

        assert paths_of(problems) == ["tables[0].columns[1].name"]
        assert matches(problems[0].message, EMPTY)

    @pytest.mark.parametrize(
        "type_text",
        ["strng", "array<", "decimal(5,9)", "struct<>", "map<string>", "", "   "],
    )
    def test_rejects_column_types_the_hive_parser_rejects(self, type_text: str) -> None:
        problems = problems_for(
            document(
                tables=[
                    table(),
                    table_at(
                        "rates",
                        LAKE,
                        columns=[column("id", "int"), column("x", type_text)],
                    ),
                ]
            )
        )

        assert paths_of(problems) == ["tables[1].columns[1].type"]
        assert hive_error_message(type_text) in problems[0].message

    def test_reports_every_invalid_column(self) -> None:
        problems = problems_for(
            document_with_table(
                columns=[
                    column("", "int"),
                    column("ok", "string"),
                    column("bad_type", "strng"),
                    column("worse", "decimal(5,9)"),
                ]
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns[0].name",
            "tables[0].columns[2].type",
            "tables[0].columns[3].type",
        ]


class TestExcludeProblems:
    @pytest.mark.parametrize(
        ("exclude", "path", "pattern"),
        [
            pytest.param([""], "tables[0].exclude[0]", EMPTY, id="empty-glob"),
            pytest.param(
                ["**/*.tmp", ""], "tables[0].exclude[1]", EMPTY, id="second-empty-glob"
            ),
            pytest.param(
                ["/absolute/**"],
                "tables[0].exclude[0]",
                r"/|start|relative|slash",
                id="absolute-glob",
            ),
            pytest.param(
                ["**/*.tmp", "/lake/**"],
                "tables[0].exclude[1]",
                r"/|start|relative|slash",
                id="second-absolute-glob",
            ),
            pytest.param(
                "**/*.tmp", "tables[0].exclude", NOT_ARRAY, id="text-not-list"
            ),
        ],
    )
    def test_rejects_invalid_exclude_globs(
        self, exclude: object, path: str, pattern: str
    ) -> None:
        problems = problems_for(document_with_table(exclude=exclude))

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, pattern)


class TestLocationProblems:
    @pytest.mark.parametrize(
        "location",
        [
            pytest.param("s3://example-lake/lake/inventory", id="no-trailing-slash"),
            pytest.param("s3://example-lake", id="bucket-without-slash"),
            pytest.param("gs://example-lake/lake/", id="other-scheme"),
            pytest.param("http://example-lake/lake/", id="http"),
            pytest.param("s3:/example-lake/lake/", id="single-slash-scheme"),
            pytest.param("S3://example-lake/lake/", id="uppercase-scheme"),
            pytest.param("example-lake/lake/", id="no-scheme"),
            pytest.param("", id="empty"),
            pytest.param("s3://", id="no-bucket"),
            pytest.param("s3:///lake/", id="empty-bucket"),
            pytest.param("s3:///", id="empty-bucket-at-the-root"),
            pytest.param("s3://example-lake//", id="empty-first-segment"),
            pytest.param("s3://example-lake//lake/", id="leading-double-slash"),
            pytest.param("s3://example-lake/lake//inventory/", id="inner-double-slash"),
            pytest.param(
                "s3://example-lake/lake/inventory//", id="trailing-double-slash"
            ),
            pytest.param(
                "s3://Example-Lake/lake/inventory", id="invalid-bucket-and-no-slash"
            ),
            pytest.param("s3://Example-Lake", id="invalid-bucket-and-no-root-slash"),
            pytest.param(
                "S3://Example-Lake/lake/", id="invalid-bucket-and-scheme-case"
            ),
            pytest.param(
                "s3://ab/lake//inventory/", id="short-bucket-and-double-slash"
            ),
        ],
    )
    def test_rejects_malformed_locations_with_the_pattern_alone(
        self, location: str
    ) -> None:
        problems = problems_for(document(tables=[table(), table_at("rates", location)]))

        assert paths_of(problems) == ["tables[1].location"]
        assert matches(problems[0].message, PATTERN_MISMATCH)
        assert not matches(problems[0].message, r"bucket")

    @pytest.mark.parametrize("bucket", FORMERLY_PATTERN_REJECTED_BUCKETS)
    def test_leaves_a_well_shaped_location_in_an_invalid_bucket_to_the_bucket_rule(
        self, bucket: str
    ) -> None:
        problems = problems_for(
            document(tables=[table(), table_at("rates", f"s3://{bucket}/lake/")])
        )

        assert paths_of(problems) == ["tables[1].location"]
        assert problems[0].message.startswith(invalid_bucket_message_start(bucket))
        assert not matches(problems[0].message, PATTERN_MISMATCH)

    @given(bucket_names, location_segments)
    def test_rejects_every_prefix_without_a_trailing_slash(
        self, bucket: str, segments: list[str]
    ) -> None:
        location = f"s3://{bucket}/" + "/".join(segments)

        problems = problems_for(document_with_table(location=location))

        assert paths_of(problems) == ["tables[0].location"]

    @given(bucket_names, location_segments)
    def test_rejects_every_location_with_an_empty_path_segment(
        self, bucket: str, segments: list[str]
    ) -> None:
        location = f"s3://{bucket}/{segments[0]}//" + "".join(
            f"{item}/" for item in segments[1:]
        )

        problems = problems_for(document_with_table(location=location))

        assert paths_of(problems) == ["tables[0].location"]


class TestBucketNameRule:
    @pytest.mark.parametrize(
        "bucket", [*FORMERLY_PATTERN_REJECTED_BUCKETS, *RULE_REJECTED_BUCKETS]
    )
    def test_rejects_a_location_whose_bucket_is_not_a_valid_bucket_name(
        self, bucket: str
    ) -> None:
        problems = problems_for(
            document_with_table(location=f"s3://{bucket}/lake/inventory/")
        )

        assert paths_of(problems) == ["tables[0].location"]

    @pytest.mark.parametrize(
        "bucket", [*FORMERLY_PATTERN_REJECTED_BUCKETS, *RULE_REJECTED_BUCKETS]
    )
    def test_names_the_bucket_in_the_problem_of_a_well_shaped_location(
        self, bucket: str
    ) -> None:
        (problem,) = problems_for(
            document_with_table(location=f"s3://{bucket}/lake/inventory/")
        )

        assert problem.path == "tables[0].location"
        assert matches(problem.message, r"bucket")
        assert bucket in problem.message
        assert problem.message.startswith(invalid_bucket_message_start(bucket))
        assert not matches(problem.message, PATTERN_MISMATCH)

    @pytest.mark.parametrize("bucket", DOT_NEXT_TO_HYPHEN_BUCKETS)
    def test_names_the_bucket_and_the_rule_when_a_dot_is_next_to_a_hyphen(
        self, bucket: str
    ) -> None:
        (problem,) = problems_for(
            document_with_table(location=f"s3://{bucket}/lake/inventory/")
        )

        assert problem.path == "tables[0].location"
        assert f"bucket {bucket!r} is not a valid S3 bucket name" in problem.message
        assert "no dot next to a hyphen" in problem.message

    @pytest.mark.parametrize("bucket", BUCKETS_WITH_A_DOT_AND_A_HYPHEN_APART)
    def test_accepts_a_dot_and_a_hyphen_that_do_not_touch(self, bucket: str) -> None:
        content = document_with_table(location=f"s3://{bucket}/lake/inventory/")

        assert built_buckets(content) == [bucket]

    def test_reports_only_the_table_with_a_dot_next_to_a_hyphen(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", "s3://my-.bucket/lake/inventory/"),
                table_at("rates", "s3://my.bucket-lake/lake/rates/"),
                table_at("customers", "s3://my.-bucket/lake/customers/"),
            )
        )

        assert paths_of(problems) == ["tables[0].location", "tables[2].location"]

    def test_reports_only_the_table_with_the_invalid_bucket(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(), table_at("rates", "s3://example..lake/lake/rates/")
            )
        )

        assert paths_of(problems) == ["tables[1].location"]

    def test_reports_every_table_with_an_invalid_bucket(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", "s3://example..lake/lake/inventory/"),
                table_at("rates", "s3://example-lake/lake/rates/"),
                table_at("customers", "s3://xn--example-lake/lake/customers/"),
            )
        )

        assert paths_of(problems) == ["tables[0].location", "tables[2].location"]

    @pytest.mark.parametrize("bucket", ["example..lake", "Example-Lake"])
    def test_reports_a_malformed_location_with_an_invalid_bucket_once(
        self, bucket: str
    ) -> None:
        (problem,) = problems_for(
            document_with_table(location=f"s3://{bucket}/lake/inventory")
        )

        assert problem.path == "tables[0].location"
        assert matches(problem.message, PATTERN_MISMATCH)
        assert not matches(problem.message, r"bucket")

    @pytest.mark.parametrize("bucket", FORMERLY_PATTERN_REJECTED_BUCKETS)
    def test_reports_every_table_with_a_formerly_rejected_bucket_by_name(
        self, bucket: str
    ) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", f"s3://{bucket}/lake/inventory/"),
                table_at("rates", "s3://example-lake/lake/rates/"),
                table_at("customers", "s3://example..lake/lake/customers/"),
            )
        )

        messages = {problem.path: problem.message for problem in problems}
        assert sorted(messages) == ["tables[0].location", "tables[2].location"]
        assert messages["tables[0].location"].startswith(
            invalid_bucket_message_start(bucket)
        )
        assert messages["tables[2].location"].startswith(
            invalid_bucket_message_start("example..lake")
        )


class TestBucketNameProperty:
    @settings(max_examples=300)
    @given(candidate_buckets)
    def test_accepts_exactly_the_buckets_the_layout_rule_accepts(
        self, bucket: str
    ) -> None:
        content = document_with_table(location=f"s3://{bucket}/data/")

        assert built_buckets(content) == (
            [bucket] if is_valid_bucket_name(bucket) else []
        )

    @settings(max_examples=300)
    @given(locations_near_the_shape)
    def test_accepts_exactly_the_locations_the_former_pattern_and_the_bucket_rule_did(
        self, location: str
    ) -> None:
        expected = (
            []
            if former_pattern_and_bucket_rule_accept(location)
            else ["tables[0].location"]
        )

        assert location_problem_paths(location) == expected


class TestSinkProblems:
    @pytest.mark.parametrize(
        ("sinks", "path", "pattern"),
        [
            pytest.param(
                [{"type": "ftp"}], "sinks[0]", r"ftp|tag|type", id="unknown-type"
            ),
            pytest.param(
                [{"type": "LOG"}], "sinks[0]", r"LOG|tag|type", id="type-case"
            ),
            pytest.param(
                [{}], "sinks[0]", r"type|tag|discriminator", id="missing-type"
            ),
            pytest.param(
                [log_sink(), {"type": "kafka"}],
                "sinks[1]",
                r"kafka|tag|type",
                id="second-sink",
            ),
            pytest.param(["log"], "sinks[0]", NOT_OBJECT, id="sink-as-text"),
            pytest.param(
                [{"type": "eventbridge"}],
                "sinks[0].busName",
                REQUIRED,
                id="missing-bus-name",
            ),
            pytest.param(
                [log_sink(), {"type": "eventbridge"}],
                "sinks[1].busName",
                REQUIRED,
                id="second-missing-bus-name",
            ),
            pytest.param(
                [bus_sink(busName="")], "sinks[0].busName", EMPTY, id="empty-bus-name"
            ),
            pytest.param(
                [log_sink(busName="crawlio-events")],
                "sinks[0].busName",
                UNKNOWN_KEY,
                id="log-sink-with-bus-name",
            ),
            pytest.param(
                [log_sink(events=["PartitionAvailable"])],
                "sinks[0].events",
                UNKNOWN_KEY,
                id="log-sink-with-old-events-key",
            ),
            pytest.param(
                [log_sink(), bus_sink(events=["PartitionAvailable"])],
                "sinks[1].events",
                UNKNOWN_KEY,
                id="eventbridge-sink-with-old-events-key",
            ),
        ],
    )
    def test_rejects_invalid_sinks(
        self, sinks: list[object], path: str, pattern: str
    ) -> None:
        problems = problems_for(document(sinks=sinks))

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, pattern)

    @pytest.mark.parametrize("sink", [log_sink, bus_sink], ids=["log", "eventbridge"])
    @pytest.mark.parametrize(
        ("sink_filter", "relative_path", "pattern"),
        [
            pytest.param({"events": []}, "events", EMPTY, id="empty-events"),
            pytest.param({"origins": []}, "origins", EMPTY, id="empty-origins"),
            pytest.param({"modes": []}, "modes", EMPTY, id="empty-modes"),
            pytest.param(
                {"events": ["TableCreated"]},
                "events[0]",
                r"PartitionAvailable",
                id="unknown-event",
            ),
            pytest.param(
                {"events": ["PartitionAvailable", "partitionremoved"]},
                "events[1]",
                r"PartitionRemoved",
                id="event-case",
            ),
            pytest.param(
                {"origins": ["cron"]},
                "origins[0]",
                r"notification|reconcile",
                id="unknown-origin",
            ),
            pytest.param(
                {"origins": ["notification", "Reconcile"]},
                "origins[1]",
                r"notification|reconcile",
                id="origin-case",
            ),
            pytest.param(
                {"modes": ["paused"]}, "modes[0]", r"active|shadow", id="unknown-mode"
            ),
            pytest.param(
                {"events": "PartitionAvailable"},
                "events",
                NOT_ARRAY,
                id="events-as-text",
            ),
            pytest.param({"modes": "active"}, "modes", NOT_ARRAY, id="modes-as-text"),
            pytest.param(
                {"types": ["x"]}, "types", UNKNOWN_KEY, id="unknown-filter-key"
            ),
            pytest.param(
                {"event": ["PartitionAvailable"]},
                "event",
                UNKNOWN_KEY,
                id="singular-events-key",
            ),
        ],
    )
    def test_rejects_invalid_sink_filters_on_every_sink_type(
        self,
        sink: Callable[..., dict[str, object]],
        sink_filter: dict[str, object],
        relative_path: str,
        pattern: str,
    ) -> None:
        problems = problems_for(document(sinks=[sink(filter=sink_filter)]))

        assert paths_of(problems) == [f"sinks[0].filter.{relative_path}"]
        assert matches(problems[0].message, pattern)

    @pytest.mark.parametrize("sink", [log_sink, bus_sink], ids=["log", "eventbridge"])
    def test_rejects_a_filter_that_is_not_an_object(
        self, sink: Callable[..., dict[str, object]]
    ) -> None:
        problems = problems_for(document(sinks=[sink(filter=["PartitionAvailable"])]))

        assert paths_of(problems) == ["sinks[0].filter"]
        assert matches(problems[0].message, NOT_OBJECT)

    @pytest.mark.parametrize("sink", [log_sink, bus_sink], ids=["log", "eventbridge"])
    def test_names_every_allowed_origin_when_rejecting_an_origin(
        self, sink: Callable[..., dict[str, object]]
    ) -> None:
        problems = problems_for(document(sinks=[sink(filter={"origins": ["cron"]})]))

        assert paths_of(problems) == ["sinks[0].filter.origins[0]"]
        assert all(matches(problems[0].message, name) for name in ORIGIN_NAMES)

    def test_accepts_all_origins_together(self) -> None:
        sink = parse(
            document(sinks=[log_sink(filter={"origins": list(ORIGIN_NAMES)})])
        ).sinks[0]

        assert present(sink.filter).origins == ORIGIN_NAMES

    def test_reports_every_invalid_filter_entry(self) -> None:
        problems = problems_for(
            document(
                sinks=[
                    log_sink(
                        filter={
                            "events": ["PartitionAvailable", "Nope", "Never"],
                            "modes": [],
                        }
                    )
                ]
            )
        )

        assert paths_of(problems) == [
            "sinks[0].filter.events[1]",
            "sinks[0].filter.events[2]",
            "sinks[0].filter.modes",
        ]


class TestCsvColumnsRule:
    def test_rejects_a_csv_table_without_columns(self) -> None:
        problems = problems_for(document_with_tables(without(csv_table(), "columns")))

        assert paths_of(problems) == ["tables[0].columns"]
        assert matches(problems[0].message, r"columns")

    def test_reports_the_csv_table_that_lacks_columns(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(),
                csv_table(),
                without(csv_table(name="rates2", location=LAKE + "rates2/"), "columns"),
            )
        )

        assert paths_of(problems) == ["tables[2].columns"]

    def test_reports_every_csv_table_without_columns(self) -> None:
        problems = problems_for(
            document_with_tables(
                without(csv_table(), "columns"),
                without(csv_table(name="rates2", location=LAKE + "rates2/"), "columns"),
            )
        )

        assert paths_of(problems) == ["tables[0].columns", "tables[1].columns"]

    def test_accepts_a_csv_table_with_columns(self) -> None:
        config = parse(document_with_tables(csv_table()))

        assert [item.name for item in present(config.tables[0].columns)] == ["comp_cd"]

    def test_accepts_parquet_and_json_tables_without_columns(self) -> None:
        config = parse(document_with_tables(table(), json_table()))

        assert [item.columns for item in config.tables] == [None, None]


class TestShadowModeRule:
    @pytest.mark.parametrize(
        ("defaults_changes", "table_changes"),
        [
            pytest.param({}, {"mode": "shadow"}, id="table-shadow-without-database"),
            pytest.param(
                {},
                {"mode": "shadow", "database": "example_lake"},
                id="table-shadow-with-the-default-database",
            ),
            pytest.param(
                {"mode": "shadow"}, {}, id="inherited-shadow-without-database"
            ),
            pytest.param(
                {"mode": "shadow"},
                {"database": "example_lake"},
                id="inherited-shadow-with-the-default-database",
            ),
            pytest.param(
                {"mode": "active"},
                {"mode": "shadow"},
                id="table-shadow-overriding-active-defaults",
            ),
        ],
    )
    def test_rejects_shadow_tables_that_share_the_default_database(
        self, defaults_changes: dict[str, object], table_changes: dict[str, object]
    ) -> None:
        problems = problems_for(
            document(
                defaults=defaults(**defaults_changes), tables=[table(**table_changes)]
            )
        )

        assert paths_of(problems) == ["tables[0].database"]
        assert matches(problems[0].message, r"shadow|database")

    @pytest.mark.parametrize(
        ("defaults_changes", "table_changes"),
        [
            pytest.param(
                {}, {"mode": "shadow", "database": "shadow_lake"}, id="table-shadow"
            ),
            pytest.param(
                {"mode": "shadow"},
                {"database": "shadow_lake"},
                id="inherited-shadow-with-own-database",
            ),
            pytest.param(
                {"mode": "shadow"},
                {"mode": "active"},
                id="table-active-overriding-shadow-defaults",
            ),
            pytest.param({"mode": "active"}, {}, id="explicit-active-defaults"),
            pytest.param({}, {"mode": "active"}, id="explicit-active-table"),
        ],
    )
    def test_accepts_tables_whose_effective_mode_needs_no_separate_database(
        self, defaults_changes: dict[str, object], table_changes: dict[str, object]
    ) -> None:
        config = parse(
            document(
                defaults=defaults(**defaults_changes), tables=[table(**table_changes)]
            )
        )

        assert len(config.tables) == 1

    def test_reports_each_table_that_shares_the_database_in_shadow_mode(self) -> None:
        problems = problems_for(
            document(
                defaults=defaults(mode="shadow"),
                tables=[
                    table(database="shadow_lake"),
                    table_at("rates", LAKE + "rates/"),
                    table_at("customers", LAKE + "customers/", database="example_lake"),
                ],
            )
        )

        assert paths_of(problems) == ["tables[1].database", "tables[2].database"]


class TestUniqueTableRule:
    def test_rejects_the_same_table_name_in_the_same_database(self) -> None:
        problems = problems_for(
            document_with_tables(table(), table(location=LAKE + "other/"))
        )

        assert paths_of(problems) == ["tables[1].name"]
        assert matches(problems[0].message, DUPLICATE)

    def test_compares_the_effective_database_not_the_written_one(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(), table(location=LAKE + "other/", database="example_lake")
            )
        )

        assert paths_of(problems) == ["tables[1].name"]

    def test_rejects_duplicates_between_tables_with_the_same_explicit_database(
        self,
    ) -> None:
        problems = problems_for(
            document_with_tables(
                table(database="other_lake"),
                table(location=LAKE + "other/", database="other_lake"),
            )
        )

        assert paths_of(problems) == ["tables[1].name"]

    def test_reports_the_later_duplicate_of_each_pair(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("alpha", LAKE + "a1/"),
                table_at("alpha", LAKE + "a2/"),
                table_at("beta", LAKE + "b1/"),
                table_at("beta", LAKE + "b2/"),
            )
        )

        assert paths_of(problems) == ["tables[1].name", "tables[3].name"]

    def test_accepts_the_same_table_name_in_different_databases(self) -> None:
        config = parse(
            document_with_tables(
                table(),
                table(location=LAKE + "other/", database="other_lake"),
            )
        )

        assert [item.name for item in config.tables] == ["inventory", "inventory"]


class TestLocationOverlapRule:
    @pytest.mark.parametrize(
        ("earlier_location", "later_location"),
        [
            pytest.param(LAKE + "orders/", LAKE + "orders/", id="equal"),
            pytest.param(LAKE, LAKE + "orders/", id="later-inside-earlier"),
            pytest.param(LAKE + "orders/", LAKE, id="earlier-inside-later"),
            pytest.param(LAKE + "orders/", LAKE + "orders/archive/", id="nested"),
            pytest.param(
                "s3://example-lake/", LAKE + "orders/", id="inside-bucket-root"
            ),
            pytest.param(
                LAKE + "orders/", "s3://example-lake/", id="bucket-root-after"
            ),
            pytest.param("s3://example-lake/", "s3://example-lake/", id="two-roots"),
        ],
    )
    def test_reports_the_later_table_naming_the_earlier_one(
        self, earlier_location: str, later_location: str
    ) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("orders", earlier_location),
                table_at("returns", later_location),
            )
        )

        assert paths_of(problems) == ["tables[1].location"]
        assert matches(problems[0].message, r"orders")

    @pytest.mark.parametrize(
        ("earlier_location", "later_location"),
        [
            pytest.param(LAKE + "orders/", LAKE + "orders2/", id="shared-name-prefix"),
            pytest.param(LAKE + "orders/", LAKE + "returns/", id="siblings"),
            pytest.param(
                "s3://example-lake/lake/",
                "s3://example-lake2/lake/",
                id="shared-bucket-prefix",
            ),
            pytest.param(
                "s3://example-lake/lake/", "s3://other-lake/lake/", id="other-bucket"
            ),
            pytest.param(LAKE + "a/b/", LAKE + "a/c/", id="shared-parent"),
            pytest.param(
                "s3://example-lake/", "s3://other-lake/", id="two-roots-in-two-buckets"
            ),
            pytest.param(
                "s3://example-lake/",
                "s3://other-lake/lake/",
                id="root-and-other-bucket",
            ),
        ],
    )
    def test_accepts_locations_that_only_look_alike(
        self, earlier_location: str, later_location: str
    ) -> None:
        config = parse(
            document_with_tables(
                table_at("orders", earlier_location),
                table_at("returns", later_location),
            )
        )

        assert [item.location for item in config.tables] == [
            earlier_location,
            later_location,
        ]

    def test_reports_each_overlapping_pair_once_on_the_later_table(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("alpha", LAKE),
                table_at("beta", LAKE + "a/"),
                table_at("gamma", LAKE + "a/b/"),
            )
        )
        gamma_messages = [
            problem.message
            for problem in problems
            if problem.path == "tables[2].location"
        ]

        assert paths_of(problems) == [
            "tables[1].location",
            "tables[2].location",
            "tables[2].location",
        ]
        assert sum("alpha" in message for message in gamma_messages) == 1
        assert sum("beta" in message for message in gamma_messages) == 1

    def test_reports_tables_that_overlap_across_databases(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("orders", LAKE + "orders/"),
                table_at("orders", LAKE + "orders/", database="other_lake"),
            )
        )

        assert paths_of(problems) == ["tables[1].location"]

    def test_leaves_non_overlapping_tables_unreported_between_overlapping_ones(
        self,
    ) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("alpha", LAKE + "a/"),
                table_at("beta", LAKE + "b/"),
                table_at("gamma", LAKE + "a/inner/"),
            )
        )

        assert paths_of(problems) == ["tables[2].location"]
        assert matches(problems[0].message, r"alpha")


class TestColumnNameRules:
    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(["id", "id"], id="identical"),
            pytest.param(["id", "ID"], id="upper-case-duplicate"),
            pytest.param(["Id", "iD"], id="mixed-case-duplicate"),
        ],
    )
    def test_rejects_duplicate_column_names_ignoring_case(
        self, names: list[str]
    ) -> None:
        problems = problems_for(
            document_with_table(columns=[column(name, "int") for name in names])
        )

        assert paths_of(problems) == ["tables[0].columns[1].name"]
        assert matches(problems[0].message, DUPLICATE)

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param([" id", "ID"], id="leading-space"),
            pytest.param(["id ", "Id"], id="trailing-space"),
            pytest.param(["\u00a0id\u3000", "ID"], id="non-ascii-padding"),
            pytest.param(["\u00a0id", "id\u2003"], id="non-ascii-padding-both-sides"),
            pytest.param(["\tId\n", "\u00a0iD"], id="mixed-padding"),
        ],
    )
    def test_rejects_duplicate_column_names_after_trimming_and_ignoring_case(
        self, names: list[str]
    ) -> None:
        problems = problems_for(
            document_with_table(columns=[column(name, "int") for name in names])
        )

        assert paths_of(problems) == ["tables[0].columns[1].name"]
        assert matches(problems[0].message, DUPLICATE)

    def test_keeps_whitespace_inside_a_column_name_when_comparing(self) -> None:
        config = parse(
            document_with_table(
                columns=[
                    column("first name", "string"),
                    column("first\u00a0name", "int"),
                ]
            )
        )

        assert len(present(config.tables[0].columns)) == 2

    def test_reports_every_later_duplicate_column(self) -> None:
        problems = problems_for(
            document_with_table(
                columns=[
                    column("alpha", "int"),
                    column("beta", "int"),
                    column("ALPHA", "int"),
                    column("Beta", "int"),
                ]
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns[2].name",
            "tables[0].columns[3].name",
        ]

    def test_reports_duplicate_columns_of_the_right_table(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(columns=[column("id", "int")]),
                table_at(
                    "rates",
                    LAKE + "rates/",
                    columns=[
                        column("a", "int"),
                        column("b", "int"),
                        column("A", "int"),
                    ],
                ),
            )
        )

        assert paths_of(problems) == ["tables[1].columns[2].name"]

    def test_accepts_the_same_column_names_in_different_tables(self) -> None:
        config = parse(
            document_with_tables(
                table(columns=[column("id", "int")]),
                table_at("rates", LAKE + "rates/", columns=[column("id", "int")]),
            )
        )

        assert [len(present(item.columns)) for item in config.tables] == [1, 1]

    @pytest.mark.parametrize(
        "column_name", ["arrivalyear", "ArrivalYear", "ARRIVALYEAR"]
    )
    def test_rejects_a_column_named_like_an_inherited_partition_key(
        self, column_name: str
    ) -> None:
        problems = problems_for(
            document(
                defaults=defaults(
                    partitionKeys=[
                        partition_key("arrivalyear", "arrivalYear={value}"),
                        partition_key("arrivalmonth", "arrivalMonth={value}"),
                    ]
                ),
                tables=[
                    table(columns=[column("id", "int"), column(column_name, "int")])
                ],
            )
        )

        assert paths_of(problems) == ["tables[0].columns[1].name"]
        assert matches(problems[0].message, r"partition")

    def test_rejects_a_column_named_like_a_table_partition_key(self) -> None:
        problems = problems_for(
            document_with_table(
                partitionKeys=[partition_key("region", "region={value}")],
                columns=[column("Region", "string"), column("id", "int")],
            )
        )

        assert paths_of(problems) == ["tables[0].columns[0].name"]

    @pytest.mark.parametrize(
        "column_name",
        [
            pytest.param(" Region", id="leading-space"),
            pytest.param("region\t", id="trailing-tab"),
            pytest.param("\u00a0Region\u3000", id="non-ascii-padding"),
        ],
    )
    def test_rejects_a_column_named_like_a_partition_key_after_trimming(
        self, column_name: str
    ) -> None:
        problems = problems_for(
            document_with_table(
                partitionKeys=[partition_key("region", "region={value}")],
                columns=[column(column_name, "string"), column("id", "int")],
            )
        )

        assert paths_of(problems) == ["tables[0].columns[0].name"]
        assert matches(problems[0].message, r"partition")

    def test_reports_each_column_colliding_with_a_partition_key(self) -> None:
        problems = problems_for(
            document_with_table(
                partitionKeys=[
                    partition_key("year", "year={value}"),
                    partition_key("month", "month={value}"),
                ],
                columns=[
                    column("month", "int"),
                    column("id", "int"),
                    column("YEAR", "int"),
                ],
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns[0].name",
            "tables[0].columns[2].name",
        ]

    def test_uses_only_the_partition_keys_of_the_table_that_override_the_defaults(
        self,
    ) -> None:
        config = parse(
            document(
                defaults=defaults(
                    partitionKeys=[partition_key("arrivalyear", "year={value}")]
                ),
                tables=[
                    table(
                        partitionKeys=[partition_key("region", "region={value}")],
                        columns=[column("arrivalyear", "int")],
                    )
                ],
            )
        )

        assert present(config.tables[0].columns)[0].name == "arrivalyear"

    def test_treats_an_empty_table_partition_key_list_as_no_partition_keys(
        self,
    ) -> None:
        config = parse(
            document(
                defaults=defaults(
                    partitionKeys=[partition_key("arrivalyear", "year={value}")]
                ),
                tables=[
                    table(partitionKeys=[], columns=[column("arrivalyear", "int")])
                ],
            )
        )

        assert config.tables[0].partition_keys == ()

    def test_checks_partition_key_collisions_for_each_table_separately(self) -> None:
        problems = problems_for(
            document(
                defaults=defaults(partitionKeys=[partition_key("dt", "dt={value}")]),
                tables=[
                    table(columns=[column("id", "int")]),
                    table_at("rates", LAKE + "rates/", columns=[column("dt", "date")]),
                    table_at(
                        "customers",
                        LAKE + "customers/",
                        partitionKeys=[],
                        columns=[column("dt", "date")],
                    ),
                ],
            )
        )

        assert paths_of(problems) == ["tables[1].columns[0].name"]


class TestPartitionKeyNameRule:
    def test_rejects_duplicate_partition_key_names_in_the_defaults(self) -> None:
        problems = problems_for(
            document_with_defaults(
                partitionKeys=[
                    partition_key("dt", "dt={value}"),
                    partition_key("region", "region={value}"),
                    partition_key("dt", "day={value}"),
                ]
            )
        )

        assert paths_of(problems) == ["defaults.partitionKeys[2].name"]
        assert matches(problems[0].message, DUPLICATE)

    def test_rejects_duplicate_partition_key_names_in_a_table(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(),
                table_at(
                    "rates",
                    LAKE + "rates/",
                    partitionKeys=[
                        partition_key("dt", "dt={value}"),
                        partition_key("dt", "{value}"),
                    ],
                ),
            )
        )

        assert paths_of(problems) == ["tables[1].partitionKeys[1].name"]

    def test_reports_every_later_duplicate_partition_key(self) -> None:
        problems = problems_for(
            document_with_defaults(
                partitionKeys=[
                    partition_key("a", "a={value}"),
                    partition_key("b", "b={value}"),
                    partition_key("a", "x={value}"),
                    partition_key("b", "y={value}"),
                ]
            )
        )

        assert paths_of(problems) == [
            "defaults.partitionKeys[2].name",
            "defaults.partitionKeys[3].name",
        ]

    def test_reports_duplicate_default_partition_keys_once_for_all_tables(
        self,
    ) -> None:
        problems = problems_for(
            document(
                defaults=defaults(
                    partitionKeys=[
                        partition_key("dt", "dt={value}"),
                        partition_key("dt", "day={value}"),
                    ]
                ),
                tables=[table(), table_at("rates", LAKE + "rates/")],
            )
        )

        assert paths_of(problems) == ["defaults.partitionKeys[1].name"]

    def test_accepts_the_same_key_names_in_defaults_and_in_tables(self) -> None:
        config = parse(
            document(
                defaults=defaults(partitionKeys=[partition_key("dt", "dt={value}")]),
                tables=[
                    table(partitionKeys=[partition_key("dt", "{value}")]),
                    table_at(
                        "rates",
                        LAKE + "rates/",
                        partitionKeys=[partition_key("dt", "day={value}")],
                    ),
                ],
            )
        )

        assert [len(present(item.partition_keys)) for item in config.tables] == [1, 1]


class TestConfigRulesCheck:
    def test_returns_no_problems_for_a_config_that_follows_every_rule(self) -> None:
        config = ConfigLoader().parse(FULL_EXAMPLE_DOCUMENT)

        assert ConfigRules().check(config) == ()

    def test_returns_problems_as_a_tuple_instead_of_raising(self) -> None:
        config = CrawlioConfig.model_validate_json(
            json.dumps(document_with_tables(without(csv_table(), "columns")))
        )

        problems = ConfigRules().check(config)

        assert isinstance(problems, tuple)
        assert [(problem.path) for problem in problems] == ["tables[0].columns"]
        assert isinstance(problems[0], ConfigProblem)

    def test_returns_every_problem_of_a_config_that_breaks_several_rules(self) -> None:
        config = CrawlioConfig.model_validate_json(
            json.dumps(
                document_with_tables(
                    table(mode="shadow"),
                    table(location=LAKE + "inventory/archive/"),
                )
            )
        )

        problems = ConfigRules().check(config)

        assert paths_of(problems) == [
            "tables[0].database",
            "tables[1].location",
            "tables[1].name",
        ]


class TestMultipleProblems:
    def test_reports_every_shape_problem_together(self) -> None:
        problems = problems_for(
            document(
                version=2,
                deployment="Bad Deployment",
                defaults=defaults(mode="passive"),
                tables=[table(name="Bad Name")],
                sinks=[{"type": "ftp"}],
            )
        )

        assert paths_of(problems) == [
            "defaults.mode",
            "deployment",
            "sinks[0]",
            "tables[0].name",
            "version",
        ]

    def test_reports_problems_of_every_table_and_sink_together(self) -> None:
        problems = problems_for(
            document(
                tables=[
                    table(name="Bad"),
                    table_at("rates", "s3://example-lake/lake/rates"),
                ],
                sinks=[bus_sink(busName=""), {"type": "eventbridge"}],
            )
        )

        assert paths_of(problems) == [
            "sinks[0].busName",
            "sinks[1].busName",
            "tables[0].name",
            "tables[1].location",
        ]

    def test_reports_every_rule_problem_together(self) -> None:
        problems = problems_for(
            document_with_tables(
                without(csv_table(), "columns"),
                table_at("orders", LAKE + "orders/", mode="shadow"),
                table_at("returns", LAKE + "rates/"),
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns",
            "tables[1].database",
            "tables[2].location",
        ]

    def test_reports_rule_problems_of_different_kinds_on_one_table(self) -> None:
        problems = problems_for(
            document(
                defaults=defaults(partitionKeys=[partition_key("dt", "dt={value}")]),
                tables=[
                    csv_table(
                        mode="shadow",
                        columns=[
                            column("DT", "date"),
                            column("id", "int"),
                            column("ID", "int"),
                        ],
                    )
                ],
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns[0].name",
            "tables[0].columns[2].name",
            "tables[0].database",
        ]

    def test_reports_only_shape_problems_while_the_shape_is_invalid(self) -> None:
        problems = problems_for(
            document(
                deployment="Bad Deployment",
                tables=[
                    without(csv_table(), "columns"),
                    csv_table(columns=[column("id", "int")]),
                ],
            )
        )

        assert paths_of(problems) == ["deployment"]

    def test_never_exposes_pydantic_union_tags_or_key_markers_in_paths(self) -> None:
        problems = problems_for(
            document(
                tables=[
                    table(format={"type": "csv", "delimiter": "ab"}),
                    table(format={"type": "xml"}),
                ],
                sinks=[bus_sink(busName=""), {"type": "ftp"}],
                defaults=defaults(evolution={"overrides": {"bogus": "ignore"}}),
            )
        )

        assert paths_of(problems) == [
            "defaults.evolution.overrides.bogus",
            "sinks[0].busName",
            "sinks[1]",
            "tables[0].format.delimiter",
            "tables[1].format",
        ]
        assert not any("[key]" in problem.path for problem in problems)

    def test_gives_every_problem_a_readable_message(self) -> None:
        problems = problems_for(
            document(
                version=2,
                deployment="Bad",
                tables=[table(name="Bad", format={"type": "xml"})],
                extras=1,
            )
        )

        assert paths_of(problems) == [
            "deployment",
            "extras",
            "tables[0].format",
            "tables[0].name",
            "version",
        ]
        assert all(problem.message.strip() for problem in problems)


class TestConfigError:
    def test_lists_every_problem_on_its_own_line_after_a_header(self) -> None:
        with pytest.raises(ConfigError) as raised:
            parse(document(version=2, deployment="Bad Deployment"))

        error = raised.value

        assert len(error.problems) == 2
        assert str(error).splitlines() == [
            "invalid crawlio config:",
            *(f"  {problem.path}: {problem.message}" for problem in error.problems),
        ]

    def test_lists_a_document_problem_on_one_line(self) -> None:
        with pytest.raises(ConfigError) as raised:
            ConfigLoader().parse("{not json")

        lines = str(raised.value).splitlines()

        assert lines[0] == "invalid crawlio config:"
        assert len(lines) == 2
        assert lines[1].startswith("  document: ")

    def test_lists_rule_problems_the_same_way(self) -> None:
        with pytest.raises(ConfigError) as raised:
            parse(document_with_tables(without(csv_table(), "columns")))

        error = raised.value

        assert [problem.path for problem in error.problems] == ["tables[0].columns"]
        assert (
            str(error).splitlines()[1]
            == f"  tables[0].columns: {error.problems[0].message}"
        )

    def test_is_an_exception_carrying_its_problems_as_a_tuple(self) -> None:
        with pytest.raises(ConfigError) as raised:
            parse(document(version=2))

        assert isinstance(raised.value, Exception)
        assert isinstance(raised.value.problems, tuple)
        assert all(
            isinstance(problem, ConfigProblem) for problem in raised.value.problems
        )


class TestConfigProblem:
    def test_is_an_immutable_value_object(self) -> None:
        problem = ConfigProblem("tables[0].name", "bad name")

        assert problem.path == "tables[0].name"
        assert problem.message == "bad name"
        assert problem == ConfigProblem("tables[0].name", "bad name")
        assert problem != ConfigProblem("tables[1].name", "bad name")
        with pytest.raises(FrozenInstanceError):
            assign(problem, "path", "other")

    def test_has_no_instance_dictionary(self) -> None:
        problem = ConfigProblem("document", "bad")

        assert not hasattr(problem, "__dict__")


NULL = r"null"
NULLABLE_NESTED_SETTINGS = [
    pytest.param(
        {"partitionKeys": [partition_key("dt", "dt={value}", pattern=None)]},
        "partitionKeys[0].pattern",
        id="partition-key-pattern",
    ),
    pytest.param(
        {"partitionIndex": {"name": None}},
        "partitionIndex.name",
        id="partition-index-name",
    ),
    pytest.param(
        {"evolution": {"preset": None}}, "evolution.preset", id="evolution-preset"
    ),
    pytest.param(
        {"evolution": {"overrides": None}},
        "evolution.overrides",
        id="evolution-overrides",
    ),
    pytest.param(
        {"evolution": {"bootstrap": None}},
        "evolution.bootstrap",
        id="evolution-bootstrap",
    ),
    pytest.param(
        {"evolution": {"overrides": {"columnMissing": None}}},
        "evolution.overrides.columnMissing",
        id="evolution-override-action",
    ),
    pytest.param(
        {"compatibility": {"readers": None}},
        "compatibility.readers",
        id="compatibility-readers",
    ),
    pytest.param(
        {"inspection": {"parquetTailBytes": None}},
        "inspection.parquetTailBytes",
        id="parquet-tail-bytes",
    ),
    pytest.param(
        {"inspection": {"textHeadBytes": None}},
        "inspection.textHeadBytes",
        id="text-head-bytes",
    ),
    pytest.param(
        {"inspection": {"exactCountMaxBytes": None}},
        "inspection.exactCountMaxBytes",
        id="exact-count-max-bytes",
    ),
    pytest.param(
        {"reconcile": {"lookbackHours": None}},
        "reconcile.lookbackHours",
        id="lookback-hours",
    ),
]
NULLABLE_FORMAT_OPTIONS = [
    pytest.param(
        csv_table(format={"type": "csv", "delimiter": None}),
        "delimiter",
        id="csv-delimiter",
    ),
    pytest.param(
        csv_table(format={"type": "csv", "headerLines": None}),
        "headerLines",
        id="csv-header-lines",
    ),
    pytest.param(
        csv_table(format={"type": "csv", "compression": None}),
        "compression",
        id="csv-compression",
    ),
    pytest.param(
        json_table(format={"type": "json", "compression": None}),
        "compression",
        id="json-compression",
    ),
]


class TestExplicitNullProblems:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("key", ["database", *OPTIONAL_SETTING_KEYS])
    def test_rejects_an_explicit_null_shared_setting_at_its_key(
        self, build: Callable[..., dict[str, object]], scope: str, key: str
    ) -> None:
        problems = problems_for(build(**{key: None}))

        assert paths_of(problems) == [f"{scope}.{key}"]
        assert matches(problems[0].message, NULL)

    @pytest.mark.parametrize("key", ["columns", "exclude"])
    def test_rejects_an_explicit_null_table_field_at_its_key(self, key: str) -> None:
        problems = problems_for(document_with_table(**{key: None}))

        assert paths_of(problems) == [f"tables[0].{key}"]
        assert matches(problems[0].message, NULL)

    def test_reports_null_columns_of_a_csv_table_once_at_the_columns(self) -> None:
        problems = problems_for(document_with_tables(csv_table(columns=None)))

        assert paths_of(problems) == ["tables[0].columns"]
        assert matches(problems[0].message, NULL)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(("changes", "relative_path"), NULLABLE_NESTED_SETTINGS)
    def test_rejects_an_explicit_null_nested_setting_at_its_key(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        changes: dict[str, object],
        relative_path: str,
    ) -> None:
        problems = problems_for(build(**changes))

        assert paths_of(problems) == [f"{scope}.{relative_path}"]
        assert matches(problems[0].message, NULL)

    @pytest.mark.parametrize(("content", "key"), NULLABLE_FORMAT_OPTIONS)
    def test_rejects_an_explicit_null_format_option_at_its_key(
        self, content: dict[str, object], key: str
    ) -> None:
        problems = problems_for(document_with_tables(content))

        assert paths_of(problems) == [f"tables[0].format.{key}"]
        assert matches(problems[0].message, NULL)

    def test_treats_a_null_csv_quote_character_like_an_omitted_one(self) -> None:
        with_null = parse(
            document_with_tables(csv_table(format={"type": "csv", "quoteChar": None}))
        )
        omitted = parse(document_with_tables(csv_table(format={"type": "csv"})))

        assert with_null.tables[0].format == omitted.tables[0].format

    def test_rejects_a_null_sinks_list_instead_of_defaulting_the_log_sink(
        self,
    ) -> None:
        problems = problems_for(document(sinks=None))

        assert paths_of(problems) == ["sinks"]
        assert matches(problems[0].message, NULL)

    @pytest.mark.parametrize("sink", [log_sink, bus_sink], ids=["log", "eventbridge"])
    def test_rejects_a_null_sink_filter_at_its_key(
        self, sink: Callable[..., dict[str, object]]
    ) -> None:
        problems = problems_for(document(sinks=[log_sink(), sink(filter=None)]))

        assert paths_of(problems) == ["sinks[1].filter"]
        assert matches(problems[0].message, NULL)

    @pytest.mark.parametrize("sink", [log_sink, bus_sink], ids=["log", "eventbridge"])
    @pytest.mark.parametrize("key", ["events", "origins", "modes"])
    def test_rejects_a_null_sink_filter_list_at_its_key(
        self, sink: Callable[..., dict[str, object]], key: str
    ) -> None:
        problems = problems_for(document(sinks=[sink(filter={key: None})]))

        assert paths_of(problems) == [f"sinks[0].filter.{key}"]
        assert matches(problems[0].message, NULL)

    def test_rejects_a_null_bus_name_at_its_key(self) -> None:
        problems = problems_for(document(sinks=[log_sink(), bus_sink(busName=None)]))

        assert paths_of(problems) == ["sinks[1].busName"]
        assert matches(problems[0].message, NULL)

    def test_reports_every_explicit_null_of_a_document(self) -> None:
        problems = problems_for(
            document(
                defaults=defaults(timezone=None),
                tables=[
                    table(mode=None),
                    table_at("rates", LAKE + "rates/", exclude=None),
                ],
                sinks=None,
            )
        )

        assert paths_of(problems) == [
            "defaults.timezone",
            "sinks",
            "tables[0].mode",
            "tables[1].exclude",
        ]

    @pytest.mark.parametrize(
        ("content", "path"),
        [
            pytest.param(document(deployment=None), "deployment", id="deployment"),
            pytest.param(document(defaults=None), "defaults", id="defaults"),
            pytest.param(
                document_with_defaults(database=None),
                "defaults.database",
                id="defaults-database",
            ),
            pytest.param(document(tables=None), "tables", id="tables"),
            pytest.param(
                document_with_table(name=None), "tables[0].name", id="table-name"
            ),
            pytest.param(
                document_with_table(location=None),
                "tables[0].location",
                id="table-location",
            ),
            pytest.param(
                document_with_table(format=None), "tables[0].format", id="table-format"
            ),
            pytest.param(
                document_with_table(columns=[{"name": None, "type": "int"}]),
                "tables[0].columns[0].name",
                id="column-name",
            ),
            pytest.param(
                document_with_table(columns=[{"name": "id", "type": None}]),
                "tables[0].columns[0].type",
                id="column-type",
            ),
            pytest.param(
                document(sinks=[log_sink(), bus_sink(busName=None)]),
                "sinks[1].busName",
                id="bus-name",
            ),
        ],
    )
    def test_rejects_an_explicit_null_for_a_required_field(
        self, content: dict[str, object], path: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]
        assert problems[0].message.strip()


UNKNOWN_INTEGRITY_MODES = [
    pytest.param("md5", id="unknown"),
    pytest.param("SHA256", id="uppercase-sha256"),
    pytest.param("ETag", id="mixed-case-etag"),
    pytest.param("", id="empty"),
    pytest.param(" sha256", id="padded"),
]
NON_STRING_INTEGRITY_VALUES = [
    pytest.param(True, id="boolean"),
    pytest.param(1, id="integer"),
    pytest.param({"mode": "sha256"}, id="object"),
    pytest.param(["sha256"], id="array"),
]


class TestParsedIntegrity:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("mode", INTEGRITY_MODES)
    def test_keeps_a_valid_integrity_mode(
        self, build: Callable[..., dict[str, object]], scope: str, mode: str
    ) -> None:
        config = parse(build(integrity=mode))

        assert settings_in(config, scope).integrity == mode

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_leaves_an_omitted_integrity_unset(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        config = parse(build())

        assert settings_in(config, scope).integrity is None

    def test_keeps_the_integrity_of_both_levels_as_written(self) -> None:
        config = parse(
            document(
                defaults=defaults(integrity="sha256"),
                tables=[table(integrity="etag")],
            )
        )

        assert config.defaults.integrity == "sha256"
        assert config.tables[0].integrity == "etag"


class TestIntegrityProblems:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("value", UNKNOWN_INTEGRITY_MODES)
    def test_rejects_an_unknown_integrity_mode_naming_the_allowed_ones(
        self, build: Callable[..., dict[str, object]], scope: str, value: str
    ) -> None:
        problems = problems_for(build(integrity=value))

        assert paths_of(problems) == [f"{scope}.integrity"]
        assert names_every_integrity_mode(problems[0].message)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("value", NON_STRING_INTEGRITY_VALUES)
    def test_rejects_a_non_string_integrity(
        self, build: Callable[..., dict[str, object]], scope: str, value: object
    ) -> None:
        problems = problems_for(build(integrity=value))

        assert paths_of(problems) == [f"{scope}.integrity"]
        assert matches(problems[0].message, NOT_INTEGRITY_MODE)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_rejects_an_explicit_null_integrity_at_its_key(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        problems = problems_for(build(integrity=None))

        assert paths_of(problems) == [f"{scope}.integrity"]
        assert matches(problems[0].message, NULL)

    def test_reports_an_invalid_integrity_at_every_level(self) -> None:
        problems = problems_for(
            document(
                defaults=defaults(integrity="md5"),
                tables=[table(integrity="SHA256")],
            )
        )

        assert paths_of(problems) == ["defaults.integrity", "tables[0].integrity"]


NUMBER_MARKER = "number-token"
BIG_INTEGER_TEXT = "1" + "0" * 400


@dataclass(frozen=True)
class IntegerSetting:
    path: str
    lowest: int
    read: Callable[[DefaultsConfig | TableConfig], int | None]

    def changes(self, value: object) -> dict[str, object]:
        *sections, key = self.path.split(".")
        changes: dict[str, object] = {key: value}
        for section in reversed(sections):
            changes = {section: changes}

        return changes


def text_with_number(content: dict[str, object], token: str) -> str:
    return json.dumps(content).replace(json.dumps(NUMBER_MARKER), token)


def setting_text(
    build: Callable[..., dict[str, object]], setting: IntegerSetting, token: str
) -> str:
    return text_with_number(build(**setting.changes(NUMBER_MARKER)), token)


def header_lines_text(token: str) -> str:
    return text_with_number(
        document_with_tables(
            csv_table(format={"type": "csv", "headerLines": NUMBER_MARKER})
        ),
        token,
    )


PARQUET_TAIL_BYTES = IntegerSetting(
    "inspection.parquetTailBytes",
    8,
    lambda settings: present(settings.inspection).parquet_tail_bytes,
)
TEXT_HEAD_BYTES = IntegerSetting(
    "inspection.textHeadBytes",
    1,
    lambda settings: present(settings.inspection).text_head_bytes,
)
EXACT_COUNT_MAX_BYTES = IntegerSetting(
    "inspection.exactCountMaxBytes",
    1,
    lambda settings: present(settings.inspection).exact_count_max_bytes,
)
REMOVAL_GRACE_SECONDS = IntegerSetting(
    "removalGraceSeconds", 0, lambda settings: settings.removal_grace_seconds
)
LOOKBACK_HOURS = IntegerSetting(
    "reconcile.lookbackHours",
    1,
    lambda settings: present(settings.reconcile).lookback_hours,
)
INTEGER_SETTINGS = [
    pytest.param(setting, id=setting.path)
    for setting in (
        PARQUET_TAIL_BYTES,
        TEXT_HEAD_BYTES,
        EXACT_COUNT_MAX_BYTES,
        REMOVAL_GRACE_SECONDS,
        LOOKBACK_HOURS,
    )
]
ZERO_ALLOWING_SETTINGS = [pytest.param(REMOVAL_GRACE_SECONDS, id="removalGraceSeconds")]
MAXIMUM_REMOVAL_GRACE_SECONDS = 2_592_000
MAXIMUM_LOOKBACK_HOURS = MAXIMUM_RECONCILE_LOOKBACK // timedelta(hours=1)
DURATION_MAXIMUMS = [
    pytest.param(
        REMOVAL_GRACE_SECONDS, MAXIMUM_REMOVAL_GRACE_SECONDS, id="removalGraceSeconds"
    ),
    pytest.param(LOOKBACK_HOURS, MAXIMUM_LOOKBACK_HOURS, id="lookbackHours"),
]
DURATION_SETTINGS = [
    pytest.param(REMOVAL_GRACE_SECONDS, id="removalGraceSeconds"),
    pytest.param(LOOKBACK_HOURS, id="lookbackHours"),
]
FAR_ABOVE_MAXIMUM_TOKENS = [
    pytest.param("1e300", id="huge-double"),
    pytest.param("1e308", id="largest-magnitude-double"),
    pytest.param("86400000000000", id="beyond-the-timedelta-range"),
    pytest.param("9007199254740993", id="beyond-exact-double-integers"),
]
INTEGER_SPELLINGS = [
    pytest.param(str, id="integer"),
    pytest.param(lambda number: f"{number}.0", id="float"),
    pytest.param(lambda number: f"{number}e0", id="exponent"),
]
INTEGRAL_NUMBER_TOKENS = [
    pytest.param("1e3", 1000, id="exponent"),
    pytest.param("7.2e1", 72, id="fraction-and-exponent"),
    pytest.param("1E3", 1000, id="capital-exponent"),
    pytest.param("1e+3", 1000, id="signed-exponent"),
    pytest.param("10000e-1", 1000, id="negative-exponent"),
    pytest.param("1000.0", 1000, id="zero-fraction"),
]
ZERO_TOKENS = ["-0.0", "0.0", "-0", "0e5", "-0e0"]
NOT_INTEGER_TOKENS = [
    pytest.param("1.5", id="fraction"),
    pytest.param("100.000001", id="small-fraction"),
    pytest.param("true", id="true"),
    pytest.param("false", id="false"),
    pytest.param('"10"', id="text"),
    pytest.param("1e400", id="float-overflowing-a-double"),
    pytest.param("-1e400", id="negative-float-overflowing-a-double"),
    pytest.param(BIG_INTEGER_TEXT, id="integer-overflowing-a-double"),
    pytest.param("-" + BIG_INTEGER_TEXT, id="negative-integer-overflowing-a-double"),
]
VERSION_ONE_TOKENS = [
    "1",
    "1.0",
    "1e0",
    "1E0",
    "10e-1",
    "0.1e1",
    pytest.param("1.00000000000000001", id="literal-rounding-to-one"),
]
NOT_VERSION_ONE_TOKENS = [
    "2",
    "2.0",
    "0.0",
    "-0.0",
    "1.5",
    "0.9999999999999999",
    "true",
    '"1"',
    '"1.0"',
    "1e400",
    pytest.param(BIG_INTEGER_TEXT, id="integer-overflowing-a-double"),
]
HEADER_LINE_TOKENS = [
    pytest.param("1.0", 1, id="one-float"),
    pytest.param("10e-1", 1, id="one-exponent"),
    pytest.param("0.0", 0, id="zero-float"),
    pytest.param("-0.0", 0, id="negative-zero"),
]
NOT_HEADER_LINE_TOKENS = [
    "1.5",
    "2.0",
    "-1.0",
    "1e3",
    "true",
    '"1"',
    "1e400",
    pytest.param(BIG_INTEGER_TEXT, id="integer-overflowing-a-double"),
]
NON_JSON_NUMBER_TOKENS = ["NaN", "Infinity", "-Infinity"]
NUMBER_POSITIONS = [
    pytest.param(document(version=NUMBER_MARKER), id="version"),
    pytest.param(
        document_with_defaults(reconcile={"lookbackHours": NUMBER_MARKER}),
        id="lookback-hours",
    ),
    pytest.param(
        document_with_tables(
            csv_table(format={"type": "csv", "headerLines": NUMBER_MARKER})
        ),
        id="header-lines",
    ),
]


class TestIntegralNumbers:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("setting", INTEGER_SETTINGS)
    @pytest.mark.parametrize(("token", "expected"), INTEGRAL_NUMBER_TOKENS)
    def test_accepts_an_integral_number_and_stores_it_as_an_int(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        token: str,
        expected: int,
    ) -> None:
        config = ConfigLoader().parse(setting_text(build, setting, token))

        stored = setting.read(settings_in(config, scope))
        assert stored == expected
        assert type(stored) is int

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("setting", ZERO_ALLOWING_SETTINGS)
    @pytest.mark.parametrize("token", ZERO_TOKENS)
    def test_accepts_zero_in_every_spelling_as_the_int_zero(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        token: str,
    ) -> None:
        config = ConfigLoader().parse(setting_text(build, setting, token))

        stored = setting.read(settings_in(config, scope))
        assert stored == 0
        assert type(stored) is int

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("token", ZERO_TOKENS)
    def test_rejects_zero_in_every_spelling_for_the_exact_count_limit(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        token: str,
    ) -> None:
        problems = problems_in_text(setting_text(build, EXACT_COUNT_MAX_BYTES, token))

        assert paths_of(problems) == [f"{scope}.{EXACT_COUNT_MAX_BYTES.path}"]
        assert matches(problems[0].message, TOO_SMALL)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("setting", INTEGER_SETTINGS)
    @pytest.mark.parametrize("token", NOT_INTEGER_TOKENS)
    def test_rejects_a_value_that_is_not_an_integral_double(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        token: str,
    ) -> None:
        problems = problems_in_text(setting_text(build, setting, token))

        assert paths_of(problems) == [f"{scope}.{setting.path}"]

    @pytest.mark.parametrize("token", VERSION_ONE_TOKENS)
    def test_accepts_version_one_in_every_spelling_as_an_int(self, token: str) -> None:
        text = text_with_number(document(version=NUMBER_MARKER), token)

        config = ConfigLoader().parse(text)

        assert config.version == 1
        assert type(config.version) is int

    @pytest.mark.parametrize("token", NOT_VERSION_ONE_TOKENS)
    def test_rejects_every_version_that_is_not_the_number_one(self, token: str) -> None:
        text = text_with_number(document(version=NUMBER_MARKER), token)

        problems = problems_in_text(text)

        assert paths_of(problems) == ["version"]

    @pytest.mark.parametrize(("token", "expected"), HEADER_LINE_TOKENS)
    def test_accepts_an_integral_header_line_count_as_an_int(
        self, token: str, expected: int
    ) -> None:
        config = ConfigLoader().parse(header_lines_text(token))
        csv_format = config.tables[0].format

        assert isinstance(csv_format, CsvFormatConfig)
        assert csv_format.header_lines == expected
        assert type(csv_format.header_lines) is int

    @pytest.mark.parametrize("token", NOT_HEADER_LINE_TOKENS)
    def test_rejects_a_header_line_count_that_is_not_zero_or_one(
        self, token: str
    ) -> None:
        problems = problems_in_text(header_lines_text(token))

        assert paths_of(problems) == ["tables[0].format.headerLines"]

    @pytest.mark.parametrize("content", NUMBER_POSITIONS)
    @pytest.mark.parametrize("token", NON_JSON_NUMBER_TOKENS)
    def test_reports_the_non_standard_number_tokens_as_invalid_json(
        self, content: dict[str, object], token: str
    ) -> None:
        problems = problems_in_text(text_with_number(content, token))

        assert paths_of(problems) == ["document"]
        assert matches(problems[0].message, "json")


class TestIntegerSettingMinimums:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("setting", INTEGER_SETTINGS)
    @pytest.mark.parametrize("spell", INTEGER_SPELLINGS)
    def test_accepts_the_lowest_allowed_number_in_every_spelling(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        spell: Callable[[int], str],
    ) -> None:
        text = setting_text(build, setting, spell(setting.lowest))

        config = ConfigLoader().parse(text)

        assert setting.read(settings_in(config, scope)) == setting.lowest

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("setting", INTEGER_SETTINGS)
    @pytest.mark.parametrize("spell", INTEGER_SPELLINGS)
    def test_rejects_the_number_just_below_the_lowest_allowed_one(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        spell: Callable[[int], str],
    ) -> None:
        text = setting_text(build, setting, spell(setting.lowest - 1))

        problems = problems_in_text(text)

        assert paths_of(problems) == [f"{scope}.{setting.path}"]
        assert matches(problems[0].message, TOO_SMALL)


class TestDurationMaximums:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(("setting", "highest"), DURATION_MAXIMUMS)
    @pytest.mark.parametrize("spell", INTEGER_SPELLINGS)
    def test_accepts_the_highest_allowed_number_in_every_spelling(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        highest: int,
        spell: Callable[[int], str],
    ) -> None:
        text = setting_text(build, setting, spell(highest))

        config = ConfigLoader().parse(text)

        stored = setting.read(settings_in(config, scope))
        assert stored == highest
        assert type(stored) is int

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(("setting", "highest"), DURATION_MAXIMUMS)
    @pytest.mark.parametrize("spell", INTEGER_SPELLINGS)
    def test_rejects_the_number_just_above_the_highest_allowed_one(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        highest: int,
        spell: Callable[[int], str],
    ) -> None:
        text = setting_text(build, setting, spell(highest + 1))

        problems = problems_in_text(text)

        assert paths_of(problems) == [f"{scope}.{setting.path}"]
        assert str(highest) in problems[0].message

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("setting", DURATION_SETTINGS)
    @pytest.mark.parametrize("token", FAR_ABOVE_MAXIMUM_TOKENS)
    def test_rejects_numbers_far_above_the_highest_allowed_one(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        token: str,
    ) -> None:
        problems = problems_in_text(setting_text(build, setting, token))

        assert paths_of(problems) == [f"{scope}.{setting.path}"]

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(("setting", "highest"), DURATION_MAXIMUMS)
    @given(data=st.data())
    def test_rejects_every_integer_above_the_highest_allowed_one(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        highest: int,
        data: st.DataObject,
    ) -> None:
        number = data.draw(st.integers(min_value=highest + 1, max_value=10**300))

        problems = problems_for(build(**setting.changes(number)))

        assert paths_of(problems) == [f"{scope}.{setting.path}"]

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(("setting", "highest"), DURATION_MAXIMUMS)
    @given(data=st.data())
    def test_accepts_every_integer_from_the_lowest_to_the_highest_allowed_one(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: IntegerSetting,
        highest: int,
        data: st.DataObject,
    ) -> None:
        number = data.draw(st.integers(min_value=setting.lowest, max_value=highest))

        config = parse(build(**setting.changes(number)))

        assert setting.read(settings_in(config, scope)) == number


class TestLookbackHoursReceiptRetentionLimit:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_accepts_the_receipt_retention_less_one_day(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        config = parse(build(**LOOKBACK_HOURS.changes(1056)))

        assert LOOKBACK_HOURS.read(settings_in(config, scope)) == 1056

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("hours", [1057, 2160])
    def test_rejects_a_lookback_beyond_the_receipt_retention_naming_the_maximum(
        self, build: Callable[..., dict[str, object]], scope: str, hours: int
    ) -> None:
        problems = problems_for(build(**LOOKBACK_HOURS.changes(hours)))

        assert paths_of(problems) == [f"{scope}.reconcile.lookbackHours"]
        assert "1056" in problems[0].message


EXPECTED_PATTERNS = [
    pytest.param("DEPLOYMENT_PATTERN", r"^[a-z0-9][a-z0-9-]{1,62}$", id="deployment"),
    pytest.param("GLUE_NAME_PATTERN", r"^[a-z0-9_]{1,255}$", id="glue-name"),
    pytest.param(
        "S3_PREFIX_PATTERN",
        r"^s3://[^/]+/([^/]+/)*$",
        id="s3-prefix",
    ),
    pytest.param(
        "PARTITION_SEGMENT_PATTERN",
        r"^(?![^/]*\{value\}[^/]*\{value\})[^/]*\{value\}[^/]*$",
        id="partition-segment",
    ),
    pytest.param("RELATIVE_GLOB_PATTERN", r"^[^/]", id="relative-glob"),
    pytest.param("SINGLE_LINE_PATTERN", r"^[^\n\r]*$", id="single-line"),
]
SHORTHAND_CHARACTER_CLASS = re.compile(r"(?<!\\)(?:\\\\)*\\[dDwWsS]")
GLUE_NAME_FIELDS = [
    pytest.param(
        lambda value: document_with_defaults(database=value),
        "defaults.database",
        id="defaults-database",
    ),
    pytest.param(
        lambda value: document_with_table(database=value),
        "tables[0].database",
        id="table-database",
    ),
    pytest.param(
        lambda value: document_with_table(name=value),
        "tables[0].name",
        id="table-name",
    ),
    pytest.param(
        lambda value: document_with_defaults(
            partitionKeys=[partition_key(value, "{value}")]
        ),
        "defaults.partitionKeys[0].name",
        id="defaults-partition-key-name",
    ),
    pytest.param(
        lambda value: document_with_table(
            partitionKeys=[partition_key(value, "{value}")]
        ),
        "tables[0].partitionKeys[0].name",
        id="table-partition-key-name",
    ),
]
GLUE_NAME_ACCEPTED = [
    "a",
    "0",
    "_",
    "a_0",
    pytest.param("a" * 255, id="longest"),
]
GLUE_NAME_REJECTED = [
    pytest.param("a\n", id="trailing-newline"),
    pytest.param("\na", id="leading-newline"),
    pytest.param("", id="empty"),
    pytest.param("a" * 256, id="too-long"),
    pytest.param("A", id="uppercase"),
    pytest.param("a-b", id="hyphen"),
    pytest.param("a.b", id="dot"),
    pytest.param("a b", id="space"),
    pytest.param("\u00e9", id="accented-letter"),
    pytest.param("\u0663", id="arabic-indic-digit"),
    pytest.param("\uff41", id="fullwidth-letter"),
]
DEPLOYMENT_ACCEPTED = [
    "ab",
    "0-1",
    "a--",
    pytest.param("a" * 63, id="longest"),
]
DEPLOYMENT_REJECTED = [
    pytest.param("example-dev\n", id="trailing-newline"),
    pytest.param("\nexample-dev", id="leading-newline"),
    pytest.param("e", id="single-character"),
    pytest.param("e" * 64, id="too-long"),
    pytest.param("-ab", id="leading-hyphen"),
    pytest.param("ab_c", id="underscore"),
    pytest.param("AB", id="uppercase"),
    pytest.param("ab\u0663", id="arabic-indic-digit"),
    pytest.param("ab\uff41", id="fullwidth-letter"),
]
PARTITION_INDEX_NAME_ACCEPTED = [
    "a",
    "My Index.v2",
    "index with spaces",
    " ",
    "a/b",
    "\u00e9",
    pytest.param("a\n", id="trailing-newline"),
    pytest.param("\na", id="leading-newline"),
    pytest.param("a" * 1000, id="very-long"),
]
LOCATIONS_ACCEPTED = [
    "s3://example-lake/lake/",
    "s3://a.b/x/",
    "s3://abc/x y/",
    "s3://abc/\u00dcn\u00ef/",
    "s3://abc/a/b/c/",
    pytest.param("s3://example-lake/", id="bucket-root"),
    pytest.param("s3://abc/", id="short-bucket-root"),
    pytest.param("s3://a.b/", id="dotted-bucket-root"),
    pytest.param("s3://example-lake/la\nke/", id="line-feed-inside-a-segment"),
    pytest.param("s3://abc/\nlake/", id="line-feed-opening-a-segment"),
    pytest.param("s3://abc/lake\n/", id="line-feed-closing-a-segment"),
    pytest.param("s3://abc/\n/", id="line-feed-segment"),
    pytest.param("s3://abc/la\rke/", id="carriage-return-inside-a-segment"),
    pytest.param("s3://abc/a/b\nc/d/", id="line-feed-in-a-nested-segment"),
]
LOCATIONS_REJECTED = [
    pytest.param("s3://example-lake/\n", id="line-feed-after-bucket-root"),
    pytest.param("s3://example-lake/lake/\n", id="trailing-newline"),
    pytest.param("s3://example-lake/lake/ ", id="trailing-space-segment"),
    pytest.param(" s3://example-lake/lake/", id="leading-space"),
    pytest.param("\ns3://example-lake/lake/", id="leading-newline"),
]
SEGMENTS_ACCEPTED = [
    "{value}",
    "dt={value}",
    "{value}.d",
    "a{value}b",
    "\u00e9={value}",
    "x y={value}",
    "{{value}",
    "{value}}",
    pytest.param("{value}\n", id="trailing-newline"),
    pytest.param("\n{value}", id="leading-newline"),
]
SEGMENTS_REJECTED = [
    pytest.param("", id="empty"),
    "dt=",
    "{value}{value}",
    "{value}x{value}",
    "{Value}",
    "{value",
    "value}",
    "{ value }",
    "{value}/",
    "/{value}",
    "a/{value}",
    pytest.param("a/{value}{value}", id="two-placeholders-across-segments"),
    pytest.param("{value}/{value}", id="two-placeholders-and-a-slash"),
]
BLANK_TEXTS = [
    pytest.param("", id="empty"),
    pytest.param(" ", id="space"),
    pytest.param("\t", id="tab"),
    pytest.param("\n", id="line-feed"),
    pytest.param("\v", id="vertical-tab"),
    pytest.param("\f", id="form-feed"),
    pytest.param("\r", id="carriage-return"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\x1d", id="group-separator"),
    pytest.param("\x1e", id="record-separator"),
    pytest.param("\x1f", id="unit-separator"),
    pytest.param("\x85", id="next-line"),
    pytest.param("\u00a0", id="no-break-space"),
    pytest.param("\u1680", id="ogham-space-mark"),
    pytest.param("\u2000", id="en-quad"),
    pytest.param("\u2003", id="em-space"),
    pytest.param("\u2007", id="figure-space"),
    pytest.param("\u200a", id="hair-space"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\u2029", id="paragraph-separator"),
    pytest.param("\u202f", id="narrow-no-break-space"),
    pytest.param("\u205f", id="medium-mathematical-space"),
    pytest.param("\u3000", id="ideographic-space"),
    pytest.param(" \t\r\n\f\v ", id="mixed-ascii"),
    pytest.param("\u00a0\u3000\u2003", id="mixed-non-ascii"),
    pytest.param(" \u00a0\t\u3000\x85", id="mixed-ascii-and-non-ascii"),
]
NOT_BLANK_TEXTS = [
    "id",
    " id ",
    "caf\u00e9",
    pytest.param("\u200b", id="zero-width-space"),
    pytest.param("\ufeff", id="byte-order-mark"),
    pytest.param("\u2060", id="word-joiner"),
    pytest.param("\u00a0id\u3000", id="padded-with-non-ascii-whitespace"),
]
GLOBS_ACCEPTED = [
    "**/*.tmp",
    "_staging/**",
    "*",
    " leading-space",
    pytest.param("\n", id="line-feed"),
    pytest.param("\u00a0", id="no-break-space"),
]
GLOBS_REJECTED = [
    pytest.param("", id="empty"),
    pytest.param("/", id="slash"),
    pytest.param("/x", id="absolute"),
    pytest.param("/lake/**", id="absolute-glob"),
]


@pytest.fixture
def patterns() -> ModuleType:
    return import_module("crawlio.config.patterns")


class TestSharedPatterns:
    @pytest.mark.parametrize(("name", "expected"), EXPECTED_PATTERNS)
    def test_exposes_the_documented_pattern(
        self, patterns: ModuleType, name: str, expected: str
    ) -> None:
        assert getattr(patterns, name, None) == expected

    def test_exposes_no_pattern_beyond_the_documented_ones(
        self, patterns: ModuleType
    ) -> None:
        constants = {
            name
            for name, value in vars(patterns).items()
            if name.isupper() and isinstance(value, str)
        }

        assert constants == {param.values[0] for param in EXPECTED_PATTERNS}

    def test_uses_no_shorthand_character_class_in_any_pattern(
        self, patterns: ModuleType
    ) -> None:
        constants = {
            name: value
            for name, value in vars(patterns).items()
            if name.isupper() and isinstance(value, str)
        }

        offenders = [
            name
            for name, value in constants.items()
            if SHORTHAND_CHARACTER_CLASS.search(value)
        ]

        assert len(constants) >= len(EXPECTED_PATTERNS)
        assert offenders == []

    @pytest.mark.parametrize(("build", "path"), GLUE_NAME_FIELDS)
    @pytest.mark.parametrize("value", GLUE_NAME_ACCEPTED)
    def test_accepts_every_glue_name_the_pattern_allows(
        self, build: Callable[[str], dict[str, object]], path: str, value: str
    ) -> None:
        assert isinstance(parse(build(value)), CrawlioConfig)

    @pytest.mark.parametrize(("build", "path"), GLUE_NAME_FIELDS)
    @pytest.mark.parametrize("value", GLUE_NAME_REJECTED)
    def test_rejects_every_glue_name_outside_the_pattern_once_at_the_field(
        self, build: Callable[[str], dict[str, object]], path: str, value: str
    ) -> None:
        problems = problems_for(build(value))

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, PATTERN_MISMATCH)

    @pytest.mark.parametrize("value", DEPLOYMENT_ACCEPTED)
    def test_accepts_every_deployment_the_pattern_allows(self, value: str) -> None:
        assert parse(document(deployment=value)).deployment == value

    @pytest.mark.parametrize("value", DEPLOYMENT_REJECTED)
    def test_rejects_every_deployment_outside_the_pattern_once_at_the_field(
        self, value: str
    ) -> None:
        problems = problems_for(document(deployment=value))

        assert paths_of(problems) == ["deployment"]
        assert matches(problems[0].message, PATTERN_MISMATCH)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("value", PARTITION_INDEX_NAME_ACCEPTED)
    def test_accepts_every_non_empty_partition_index_name(
        self, build: Callable[..., dict[str, object]], scope: str, value: str
    ) -> None:
        config = parse(build(partitionIndex={"name": value}))

        index = present(settings_in(config, scope).partition_index)
        assert index.name == value

    @pytest.mark.parametrize("location", LOCATIONS_ACCEPTED)
    def test_accepts_every_location_the_pattern_allows(self, location: str) -> None:
        config = parse(document_with_table(location=location))

        assert config.tables[0].location == location

    @given(bucket_names)
    def test_accepts_the_root_of_every_bucket(self, bucket: str) -> None:
        location = f"s3://{bucket}/"

        config = parse(document_with_table(location=location))

        assert config.tables[0].location == location

    @pytest.mark.parametrize("location", LOCATIONS_REJECTED)
    def test_rejects_every_location_outside_the_pattern_once_at_the_field(
        self, location: str
    ) -> None:
        problems = problems_for(document_with_table(location=location))

        assert paths_of(problems) == ["tables[0].location"]
        assert matches(problems[0].message, LOCATION_PROBLEM)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("segment", SEGMENTS_ACCEPTED)
    def test_accepts_every_segment_the_pattern_allows(
        self, build: Callable[..., dict[str, object]], scope: str, segment: str
    ) -> None:
        config = parse(
            build(
                partitionKeys=[
                    partition_key("first", "first={value}"),
                    partition_key("dt", segment),
                ]
            )
        )

        keys = present(settings_in(config, scope).partition_keys)
        assert keys[1].segment == segment

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("segment", SEGMENTS_REJECTED)
    def test_reports_a_bad_segment_exactly_once_at_the_segment(
        self, build: Callable[..., dict[str, object]], scope: str, segment: str
    ) -> None:
        problems = problems_for(
            build(
                partitionKeys=[
                    partition_key("first", "first={value}"),
                    partition_key("dt", segment),
                ]
            )
        )

        assert paths_of(problems) == [f"{scope}.partitionKeys[1].segment"]

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_rejects_an_empty_partition_key_pattern(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        problems = problems_for(
            build(partitionKeys=[partition_key("dt", "dt={value}", pattern="")])
        )

        assert paths_of(problems) == [f"{scope}.partitionKeys[0].pattern"]
        assert matches(problems[0].message, EMPTY)

    @pytest.mark.parametrize("name", BLANK_TEXTS)
    def test_rejects_a_blank_column_name_once_at_the_name(self, name: str) -> None:
        problems = problems_for(
            document_with_table(columns=[column("id", "int"), column(name, "int")])
        )

        assert paths_of(problems) == ["tables[0].columns[1].name"]
        assert matches(problems[0].message, BLANK)

    @pytest.mark.parametrize("name", NOT_BLANK_TEXTS)
    def test_accepts_a_column_name_that_is_not_blank(self, name: str) -> None:
        config = parse(document_with_table(columns=[column(name, "int")]))

        assert present(config.tables[0].columns)[0].name == name

    @pytest.mark.parametrize("bus_name", BLANK_TEXTS)
    def test_rejects_a_blank_bus_name_once_at_the_name(self, bus_name: str) -> None:
        problems = problems_for(
            document(sinks=[log_sink(), bus_sink(busName=bus_name)])
        )

        assert paths_of(problems) == ["sinks[1].busName"]
        assert matches(problems[0].message, BLANK)

    @pytest.mark.parametrize("bus_name", NOT_BLANK_TEXTS)
    def test_accepts_a_bus_name_that_is_not_blank(self, bus_name: str) -> None:
        sink = parse(document(sinks=[bus_sink(busName=bus_name)])).sinks[0]

        assert isinstance(sink, EventBridgeSinkConfig)
        assert sink.bus_name == bus_name

    @pytest.mark.parametrize("glob", GLOBS_ACCEPTED)
    def test_accepts_every_exclude_glob_that_does_not_start_with_a_slash(
        self, glob: str
    ) -> None:
        config = parse(document_with_table(exclude=["**/*.log", glob]))

        assert present(config.tables[0].exclude)[1] == glob

    @pytest.mark.parametrize("glob", GLOBS_REJECTED)
    def test_rejects_an_empty_or_absolute_exclude_glob_once_at_the_item(
        self, glob: str
    ) -> None:
        problems = problems_for(document_with_table(exclude=["**/*.log", glob]))

        assert paths_of(problems) == ["tables[0].exclude[1]"]
        assert matches(problems[0].message, f"{EMPTY}|{PATTERN_MISMATCH}|/|relative")


class TestSinkFilterListProblems:
    @pytest.mark.parametrize("sink", [log_sink, bus_sink], ids=["log", "eventbridge"])
    @pytest.mark.parametrize(
        ("key", "entries", "duplicate"),
        [
            pytest.param(
                "events",
                ["PartitionAvailable", "SchemaChanged", "PartitionAvailable"],
                "PartitionAvailable",
                id="events",
            ),
            pytest.param(
                "origins",
                ["reconcile", "notification", "reconcile"],
                "reconcile",
                id="origins",
            ),
            pytest.param(
                "origins",
                ["operator", "notification", "operator"],
                "operator",
                id="operator-origins",
            ),
            pytest.param("modes", ["active", "active"], "active", id="modes"),
        ],
    )
    def test_reports_a_duplicate_entry_once_at_the_list_naming_the_value(
        self,
        sink: Callable[..., dict[str, object]],
        key: str,
        entries: list[str],
        duplicate: str,
    ) -> None:
        problems = problems_for(
            document(sinks=[log_sink(), sink(filter={key: entries})])
        )

        assert paths_of(problems) == [f"sinks[1].filter.{key}"]
        assert duplicate in problems[0].message

    def test_accepts_the_same_entry_in_different_lists_and_sinks(self) -> None:
        config = parse(
            document(
                sinks=[
                    log_sink(filter={"modes": ["active"], "origins": ["reconcile"]}),
                    bus_sink(filter={"modes": ["active"], "origins": ["reconcile"]}),
                ]
            )
        )

        assert [present(sink.filter).modes for sink in config.sinks] == [
            ("active",),
            ("active",),
        ]


class TestBooleanIsNotAnInteger:
    @pytest.mark.parametrize("flag", [True, False])
    def test_rejects_a_boolean_version(self, flag: bool) -> None:
        problems = problems_for(document(version=flag))

        assert paths_of(problems) == ["version"]

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_rejects_a_boolean_removal_grace(
        self, build: Callable[..., dict[str, object]], scope: str, flag: bool
    ) -> None:
        problems = problems_for(build(removalGraceSeconds=flag))

        assert paths_of(problems) == [f"{scope}.removalGraceSeconds"]

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(
        ("setting", "key"),
        [
            pytest.param("reconcile", "lookbackHours", id="lookback-hours"),
            pytest.param("inspection", "parquetTailBytes", id="parquet-tail-bytes"),
            pytest.param("inspection", "textHeadBytes", id="text-head-bytes"),
            pytest.param(
                "inspection", "exactCountMaxBytes", id="exact-count-max-bytes"
            ),
        ],
    )
    def test_rejects_a_boolean_in_a_nested_number_setting(
        self,
        build: Callable[..., dict[str, object]],
        scope: str,
        setting: str,
        key: str,
        flag: bool,
    ) -> None:
        problems = problems_for(build(**{setting: {key: flag}}))

        assert paths_of(problems) == [f"{scope}.{setting}.{key}"]

    @pytest.mark.parametrize("flag", [True, False])
    def test_rejects_a_boolean_header_line_count(self, flag: bool) -> None:
        problems = problems_for(
            document_with_tables(csv_table(format={"type": "csv", "headerLines": flag}))
        )

        assert paths_of(problems) == ["tables[0].format.headerLines"]


class TestEmptyListProblems:
    @pytest.mark.parametrize(
        "build_table",
        [table, json_table, csv_table],
        ids=["parquet", "json", "csv"],
    )
    def test_rejects_an_empty_column_list_for_every_format(
        self, build_table: Callable[..., dict[str, object]]
    ) -> None:
        problems = problems_for(document_with_tables(build_table(columns=[])))

        assert paths_of(problems) == ["tables[0].columns"]
        assert matches(problems[0].message, r"columns|at least 1|empty")

    def test_reports_each_table_with_an_empty_column_list(self) -> None:
        problems = problems_for(
            document_with_tables(
                table(columns=[column("id", "int")]),
                json_table(columns=[]),
                csv_table(columns=[]),
            )
        )

        assert paths_of(problems) == ["tables[1].columns", "tables[2].columns"]

    def test_accepts_an_empty_exclude_list(self) -> None:
        config = parse(document_with_table(exclude=[]))

        assert config.tables[0].exclude == ()


class TestTimeZoneNameProblems:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(
        "timezone",
        [
            "utc",
            "Utc",
            "america/chicago",
            "AMERICA/CHICAGO",
            "Europe/berlin",
            "europe/berlin",
            "Not/AZone",
            "",
            "posixrules",
            "zone.tab",
            "posix/UTC",
            "right/UTC",
            "UTC\n",
        ],
    )
    def test_rejects_names_that_are_not_canonical_iana_zones(
        self, build: Callable[..., dict[str, object]], scope: str, timezone: str
    ) -> None:
        problems = problems_for(build(timezone=timezone))

        assert paths_of(problems) == [f"{scope}.timezone"]
        assert matches(problems[0].message, r"zone")

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize(
        "timezone",
        ["Asia/Kolkata", "Pacific/Auckland", "America/Argentina/Buenos_Aires"],
    )
    def test_accepts_canonical_zones_with_several_path_parts(
        self, build: Callable[..., dict[str, object]], scope: str, timezone: str
    ) -> None:
        config = parse(build(timezone=timezone))

        assert settings_in(config, scope).timezone == timezone

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("timezone", PLACEHOLDER_TIME_ZONES)
    def test_rejects_the_non_geographic_placeholder_zones(
        self, build: Callable[..., dict[str, object]], scope: str, timezone: str
    ) -> None:
        problems = problems_for(build(timezone=timezone))

        assert paths_of(problems) == [f"{scope}.timezone"]
        assert matches(problems[0].message, r"zone")

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("timezone", LINK_TIME_ZONES)
    def test_accepts_the_names_of_zone_links(
        self, build: Callable[..., dict[str, object]], scope: str, timezone: str
    ) -> None:
        config = parse(build(timezone=timezone))

        assert settings_in(config, scope).timezone == timezone

    @given(geographic_time_zones)
    def test_accepts_every_available_zone_except_the_placeholders(
        self, timezone: str
    ) -> None:
        config = parse(document_with_table(timezone=timezone))

        assert config.tables[0].timezone == timezone

    @given(time_zones_in_the_wrong_case)
    def test_rejects_every_zone_written_in_the_wrong_case(self, timezone: str) -> None:
        problems = problems_for(document_with_defaults(timezone=timezone))

        assert paths_of(problems) == ["defaults.timezone"]

    @given(unknown_time_zones)
    def test_rejects_every_text_that_is_not_an_available_zone(
        self, timezone: str
    ) -> None:
        problems = problems_for(document_with_table(timezone=timezone))

        assert paths_of(problems) == ["tables[0].timezone"]


class TestDocumentStructureProblems:
    def test_lists_every_required_key_missing_from_an_empty_document(self) -> None:
        problems = problems_for({})

        assert paths_of(problems) == ["defaults", "deployment", "tables", "version"]
        assert all(matches(problem.message, REQUIRED) for problem in problems)

    @pytest.mark.parametrize(
        "trailer",
        [
            pytest.param(" trailing", id="text"),
            pytest.param(",", id="comma"),
            pytest.param("}", id="closing-brace"),
            pytest.param(json.dumps(document()), id="second-document"),
        ],
    )
    def test_rejects_text_after_the_document(self, trailer: str) -> None:
        problems = problems_in_text(json.dumps(document()) + trailer)

        assert paths_of(problems) == ["document"]
        assert matches(problems[0].message, "json")

    def test_accepts_whitespace_around_the_document(self) -> None:
        config = ConfigLoader().parse("\n\t " + json.dumps(document()) + " \n")

        assert config.deployment == "example-dev"

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("[" * 20000 + "]" * 20000, id="arrays"),
            pytest.param('{"a":' * 20000 + "1" + "}" * 20000, id="objects"),
        ],
    )
    def test_reports_extreme_nesting_at_the_document(self, text: str) -> None:
        problems = problems_in_text(text)

        assert paths_of(problems) == ["document"]

    @pytest.mark.parametrize(
        ("content", "path", "pattern"),
        [
            pytest.param(document(tables={}), "tables", NOT_ARRAY, id="tables-object"),
            pytest.param(
                document(tables="inventory"), "tables", NOT_ARRAY, id="tables-text"
            ),
            pytest.param(document(tables=[5]), "tables[0]", NOT_OBJECT, id="table"),
            pytest.param(document(sinks={}), "sinks", NOT_ARRAY, id="sinks-object"),
            pytest.param(document(sinks=[5]), "sinks[0]", NOT_OBJECT, id="sink"),
            pytest.param(
                document(defaults=[]), "defaults", NOT_OBJECT, id="defaults-list"
            ),
            pytest.param(
                document(defaults="example_lake"),
                "defaults",
                NOT_OBJECT,
                id="defaults-text",
            ),
            pytest.param(
                document_with_table(columns="id"),
                "tables[0].columns",
                NOT_ARRAY,
                id="columns-text",
            ),
            pytest.param(
                document_with_table(columns=["id"]),
                "tables[0].columns[0]",
                NOT_OBJECT,
                id="column",
            ),
            pytest.param(
                document_with_table(exclude={}),
                "tables[0].exclude",
                NOT_ARRAY,
                id="exclude-object",
            ),
            pytest.param(
                document_with_defaults(partitionKeys="dt"),
                "defaults.partitionKeys",
                NOT_ARRAY,
                id="partition-keys-text",
            ),
            pytest.param(
                document_with_defaults(partitionKeys=["dt"]),
                "defaults.partitionKeys[0]",
                NOT_OBJECT,
                id="partition-key",
            ),
            pytest.param(
                document_with_defaults(partitionIndex="index"),
                "defaults.partitionIndex",
                NOT_OBJECT,
                id="partition-index",
            ),
            pytest.param(
                document_with_defaults(evolution="manual"),
                "defaults.evolution",
                NOT_OBJECT,
                id="evolution",
            ),
            pytest.param(
                document_with_defaults(inspection=5),
                "defaults.inspection",
                NOT_OBJECT,
                id="inspection",
            ),
            pytest.param(
                document_with_table(reconcile=72),
                "tables[0].reconcile",
                NOT_OBJECT,
                id="reconcile",
            ),
        ],
    )
    def test_rejects_containers_of_the_wrong_kind(
        self, content: dict[str, object], path: str, pattern: str
    ) -> None:
        problems = problems_for(content)

        assert paths_of(problems) == [path]
        assert matches(problems[0].message, pattern)

    @pytest.mark.parametrize("tag", [5, None, True, ["csv"]])
    def test_rejects_a_type_tag_that_is_not_text(self, tag: object) -> None:
        format_problems = problems_for(document_with_table(format={"type": tag}))
        sink_problems = problems_for(document(sinks=[{"type": tag}]))

        assert paths_of(format_problems) == ["tables[0].format"]
        assert paths_of(sink_problems) == ["sinks[0]"]


class TestProblemOrder:
    def test_lists_shape_problems_in_document_order(self) -> None:
        problems = problems_for(
            document(
                version=2,
                deployment="Bad",
                defaults=defaults(mode="passive"),
                tables=[
                    table(name="Bad"),
                    table_at("rates", "s3://example-lake/lake/rates"),
                    table_at("customers", LAKE + "customers/", format={"type": "xml"}),
                ],
                sinks=[bus_sink(busName=""), log_sink(filter={"events": ["Nope"]})],
            )
        )

        assert [problem.path for problem in problems] == [
            "version",
            "deployment",
            "defaults.mode",
            "tables[0].name",
            "tables[1].location",
            "tables[2].format",
            "sinks[0].busName",
            "sinks[1].filter.events[0]",
        ]

    def test_lists_the_problems_of_one_list_in_index_order(self) -> None:
        problems = problems_for(
            document_with_table(
                columns=[
                    column("id", "strng"),
                    column("ok", "int"),
                    column("", "int"),
                    column("worse", "decimal(5,9)"),
                ]
            )
        )

        assert [problem.path for problem in problems] == [
            "tables[0].columns[0].type",
            "tables[0].columns[2].name",
            "tables[0].columns[3].type",
        ]

    def test_lists_the_problems_of_one_rule_in_table_order(self) -> None:
        problems = problems_for(
            document_with_tables(
                without(csv_table(), "columns"),
                table(),
                without(csv_table(name="rates2", location=LAKE + "rates2/"), "columns"),
            )
        )

        assert [problem.path for problem in problems] == [
            "tables[0].columns",
            "tables[2].columns",
        ]

    def test_reports_every_invalid_entry_of_the_filter_of_a_later_sink(self) -> None:
        problems = problems_for(
            document(
                sinks=[
                    log_sink(),
                    bus_sink(
                        filter={
                            "events": ["PartitionAvailable", "Nope"],
                            "origins": ["notification", "cron"],
                            "modes": ["active", "paused", "shadow", "idle"],
                        }
                    ),
                ]
            )
        )

        assert [problem.path for problem in problems] == [
            "sinks[1].filter.events[1]",
            "sinks[1].filter.origins[1]",
            "sinks[1].filter.modes[1]",
            "sinks[1].filter.modes[3]",
        ]


class TestCsvOptionCombinationProblems:
    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"delimiter": "ab", "quoteChar": "cd"}, id="long-both"),
            pytest.param({"delimiter": "", "quoteChar": "\n"}, id="empty-and-newline"),
            pytest.param({"delimiter": "\r", "quoteChar": ""}, id="newline-and-empty"),
        ],
    )
    def test_reports_an_invalid_quote_character_next_to_an_invalid_delimiter(
        self, options: dict[str, object]
    ) -> None:
        problems = problems_for(
            document_with_tables(csv_table(format={"type": "csv", **options}))
        )

        assert paths_of(problems) == [
            "tables[0].format.delimiter",
            "tables[0].format.quoteChar",
        ]

    def test_reports_only_the_delimiter_when_the_quote_character_is_valid(
        self,
    ) -> None:
        problems = problems_for(
            document_with_tables(
                csv_table(format={"type": "csv", "delimiter": "ab", "quoteChar": '"'})
            )
        )

        assert paths_of(problems) == ["tables[0].format.delimiter"]

    def test_reports_every_invalid_option_together(self) -> None:
        problems = problems_for(
            document_with_tables(
                csv_table(
                    format={
                        "type": "csv",
                        "delimiter": "|",
                        "quoteChar": "|",
                        "headerLines": 5,
                        "compression": "zip",
                    }
                )
            )
        )

        assert paths_of(problems) == [
            "tables[0].format.compression",
            "tables[0].format.headerLines",
            "tables[0].format.quoteChar",
        ]


class TestRuleInteractions:
    def test_reports_every_later_table_that_repeats_a_name(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("orders", LAKE + "a/"),
                table_at("orders", LAKE + "b/"),
                table_at("orders", LAKE + "c/"),
            )
        )

        assert paths_of(problems) == ["tables[1].name", "tables[2].name"]

    def test_reports_every_later_column_that_repeats_a_name(self) -> None:
        problems = problems_for(
            document_with_table(
                columns=[column("id", "int"), column("ID", "int"), column("Id", "int")]
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns[1].name",
            "tables[0].columns[2].name",
        ]

    def test_reports_every_later_partition_key_that_repeats_a_name(self) -> None:
        problems = problems_for(
            document_with_defaults(
                partitionKeys=[
                    partition_key("dt", "a={value}"),
                    partition_key("dt", "b={value}"),
                    partition_key("dt", "c={value}"),
                ]
            )
        )

        assert paths_of(problems) == [
            "defaults.partitionKeys[1].name",
            "defaults.partitionKeys[2].name",
        ]

    def test_reports_a_repeated_column_that_also_reuses_a_partition_key_name(
        self,
    ) -> None:
        problems = problems_for(
            document(
                defaults=defaults(partitionKeys=[partition_key("dt", "dt={value}")]),
                tables=[table(columns=[column("dt", "date"), column("DT", "date")])],
            )
        )

        assert paths_of(problems) == [
            "tables[0].columns[0].name",
            "tables[0].columns[1].name",
            "tables[0].columns[1].name",
        ]

    def test_accepts_a_shadow_copy_of_an_active_table_in_its_own_database(
        self,
    ) -> None:
        config = parse(
            document_with_tables(
                table(),
                table(
                    mode="shadow",
                    database="shadow_lake",
                    location=LAKE + "inventory_shadow/",
                ),
            )
        )

        assert [item.name for item in config.tables] == ["inventory", "inventory"]
        assert [item.mode for item in config.tables] == [None, "shadow"]


class TestLocationOverlapProperties:
    @given(bucket_names, location_segments, st.booleans())
    def test_reports_the_later_table_when_one_location_is_the_bucket_root(
        self, bucket: str, segments: list[str], is_root_first: bool
    ) -> None:
        root_location = location_of(bucket, [])
        prefix_location = location_of(bucket, segments)
        first, second = (
            (root_location, prefix_location)
            if is_root_first
            else (prefix_location, root_location)
        )

        problems = problems_for(
            document_with_tables(table_at("orders", first), table_at("returns", second))
        )

        assert paths_of(problems) == ["tables[1].location"]

    @given(bucket_names, location_segments, location_segments, st.booleans())
    def test_reports_the_later_table_when_one_location_extends_the_other(
        self,
        bucket: str,
        parent: list[str],
        extension: list[str],
        is_extension_first: bool,
    ) -> None:
        parent_location = location_of(bucket, parent)
        extended_location = location_of(bucket, [*parent, *extension])
        first, second = (
            (extended_location, parent_location)
            if is_extension_first
            else (parent_location, extended_location)
        )

        problems = problems_for(
            document_with_tables(table_at("orders", first), table_at("returns", second))
        )

        assert paths_of(problems) == ["tables[1].location"]

    @given(
        bucket_names,
        st.lists(location_names, max_size=3),
        location_names,
        st.from_regex(LOCATION_SEGMENT_PATTERN, fullmatch=True),
    )
    def test_accepts_sibling_locations_where_one_name_extends_the_other(
        self, bucket: str, common: list[str], name: str, suffix: str
    ) -> None:
        config = parse(
            document_with_tables(
                table_at("orders", location_of(bucket, [*common, name])),
                table_at("returns", location_of(bucket, [*common, name + suffix])),
            )
        )

        assert len(config.tables) == 2


class TestLoaderRobustness:
    @given(mutated_documents())
    def test_fails_only_with_readable_config_errors_for_any_mutated_document(
        self, text: str
    ) -> None:
        error = config_error_of(text)

        if error is None:
            return
        assert error.problems
        assert all(
            problem.path and problem.message.strip() for problem in error.problems
        )

    def test_serves_several_documents_from_one_loader(self) -> None:
        loader = ConfigLoader()

        with pytest.raises(ConfigError):
            loader.parse("{")
        config = loader.parse(json.dumps(document()))
        with pytest.raises(ConfigError) as raised:
            loader.parse(json.dumps(document(version=2)))

        assert config.deployment == "example-dev"
        assert paths_of(raised.value.problems) == ["version"]


DECODER_EXHAUSTING_LEVELS = 200_000
DEEP_ARRAYS = "[" * DECODER_EXHAUSTING_LEVELS + "]" * DECODER_EXHAUSTING_LEVELS
DEEP_OBJECTS = (
    '{"a":' * DECODER_EXHAUSTING_LEVELS + "1" + "}" * DECODER_EXHAUSTING_LEVELS
)
DEEP_ALTERNATION = (
    '[{"a":' * DECODER_EXHAUSTING_LEVELS + "1" + "}]" * DECODER_EXHAUSTING_LEVELS
)
DEEP_ARRAYS_BELOW_A_KNOWN_KEY = '{"version":' + DEEP_ARRAYS + "}"
NESTING_LIMIT_MESSAGE = r"nested deeper than 64 levels"
LONE_SURROGATE_TEXT = "a\ud800b"
COMPILER_EXHAUSTING_GROUP_LEVELS = 100_000
PATTERNS_THE_COMPILER_CANNOT_BUILD = [
    pytest.param("a{99999999999}", id="repetition-count-overflow"),
    pytest.param("a{1,99999999999}", id="repetition-range-overflow"),
    pytest.param(
        "(" * COMPILER_EXHAUSTING_GROUP_LEVELS + ")" * COMPILER_EXHAUSTING_GROUP_LEVELS,
        id="group-nesting-exhausting-the-compiler",
    ),
    pytest.param("(?u)sku", id="unicode-flag-against-the-ascii-flag"),
    pytest.param("(?iu)sku", id="unicode-flag-among-other-flags"),
    pytest.param("(?L)sku", id="locale-flag-on-a-text-pattern"),
]


def nested_lists(levels: int, leaf: JsonValue = 1) -> JsonValue:
    value: JsonValue = leaf
    for _ in range(levels):
        value = [value]

    return value


def location_id(location: JsonLocation) -> str:
    return ".".join(str(step) for step in location) or "document"


def with_reversed_keys(content: JsonValue) -> JsonValue:
    if isinstance(content, dict):
        return {
            key: with_reversed_keys(value) for key, value in reversed(content.items())
        }
    if isinstance(content, list):
        return [with_reversed_keys(item) for item in content]

    return content


def document_with_shape_problems() -> dict[str, object]:
    return document(
        version=2,
        deployment="Bad",
        defaults=defaults(mode="passive"),
        tables=[
            table(name="Bad"),
            table_at("rates", "s3://example-lake/lake/rates"),
            table_at("customers", LAKE + "customers/", format={"type": "xml"}),
        ],
        sinks=[bus_sink(busName=""), log_sink(filter={"events": ["Nope"]})],
    )


@dataclass(frozen=True, slots=True)
class RuleViolation:
    path: str
    repaired_at: JsonLocation
    repaired_to: JsonValue


RULE_VIOLATIONS = [
    RuleViolation("tables[0].columns", ("tables", 0, "format", "type"), "parquet"),
    RuleViolation("tables[1].database", ("tables", 1, "mode"), "active"),
    RuleViolation("tables[3].name", ("tables", 3, "name"), "customers_archive"),
    RuleViolation("tables[5].location", ("tables", 5, "location"), LAKE + "returns/"),
    RuleViolation(
        "tables[6].columns[1].name", ("tables", 6, "columns", 1, "name"), "price"
    ),
    RuleViolation(
        "tables[6].columns[2].name", ("tables", 6, "columns", 2, "name"), "quantity"
    ),
    RuleViolation(
        "defaults.partitionKeys[1].name",
        ("defaults", "partitionKeys", 1, "name"),
        "ds",
    ),
]


def document_with_a_problem_of_every_rule() -> dict[str, object]:
    return document(
        defaults=defaults(
            partitionKeys=[
                partition_key("dt", "dt={value}"),
                partition_key("dt", "day={value}"),
            ]
        ),
        tables=[
            without(csv_table(), "columns"),
            table_at("inventory", LAKE + "inventory/", mode="shadow"),
            table_at("customers", LAKE + "customers/"),
            table_at("customers", LAKE + "customers_archive/"),
            table_at("prices", LAKE + "prices/"),
            table_at("returns", LAKE + "prices/returns/"),
            table_at(
                "orders",
                LAKE + "orders/",
                partitionKeys=[partition_key("region", "region={value}")],
                columns=[
                    column("sku", "string"),
                    column("SKU", "string"),
                    column("region", "string"),
                ],
            ),
        ],
    )


def rule_violation_path(violation: RuleViolation) -> str:
    return violation.path


NON_ASCII_TYPES_WITH_ASCII_TWINS = [
    pytest.param("char(\u0663)", "char(3)", id="arabic-indic-digit-in-char"),
    pytest.param(
        "varchar(\u0661\u0662)", "varchar(12)", id="arabic-indic-digits-in-varchar"
    ),
    pytest.param(
        "decimal(10,\u0662)", "decimal(10,2)", id="arabic-indic-digit-in-scale"
    ),
    pytest.param(
        "decimal(\uff11\uff10,2)", "decimal(10,2)", id="fullwidth-digits-in-precision"
    ),
    pytest.param("array<char(\u0663)>", "array<char(3)>", id="digit-in-array-element"),
    pytest.param(
        "map<string,decimal(1\u0660,2)>",
        "map<string,decimal(10,2)>",
        id="digit-in-map-value",
    ),
    pytest.param(
        "struct<a:varchar(\u0663)>", "struct<a:varchar(3)>", id="digit-in-struct-field"
    ),
    pytest.param("int\u00a0", "int", id="trailing-no-break-space"),
    pytest.param("\u00a0int", "int", id="leading-no-break-space"),
    pytest.param("array<\u00a0int>", "array<int>", id="no-break-space-in-array"),
    pytest.param("map<string,\u2003int>", "map<string,int>", id="em-space-in-map"),
    pytest.param(
        "struct<a:\u3000int>", "struct<a:int>", id="ideographic-space-in-struct"
    ),
    pytest.param(
        "decimal(10,\u00a02)", "decimal(10,2)", id="no-break-space-in-decimal"
    ),
]
BUCKETS_FAILING_SHAPE_AND_RULE = (
    "Example..Lake",
    "example-lake..",
    "xn--example-lake-",
    "-example-s3alias",
    "b" * 30 + ".." + "b" * 40,
)
SHAPE_INVALID_LOCATIONS_IN_AN_INVALID_BUCKET = [
    pytest.param("s3://example..lake/lake//inventory/", id="empty-segment"),
    pytest.param("s3://example..lake", id="no-slash-after-the-bucket"),
    pytest.param("s3://example..lake/lake/inventory", id="no-trailing-slash"),
    pytest.param("http://example..lake/lake/inventory/", id="other-scheme"),
    pytest.param("S3://example..lake/lake/inventory/", id="uppercase-scheme"),
    pytest.param(" s3://example..lake/lake/inventory/", id="leading-space"),
    pytest.param("example..lake/lake/inventory/", id="no-scheme"),
    pytest.param("s3://Example..Lake/lake//", id="uppercase-bucket-double-slash"),
    pytest.param("s3://Example..Lake", id="uppercase-bucket-without-slash"),
]


class TestDecoderExhaustion:
    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(DEEP_ARRAYS, id="arrays"),
            pytest.param(DEEP_OBJECTS, id="objects"),
            pytest.param(DEEP_ALTERNATION, id="arrays-and-objects"),
            pytest.param(DEEP_ARRAYS_BELOW_A_KNOWN_KEY, id="below-a-known-key"),
        ],
    )
    def test_reports_nesting_beyond_what_the_decoder_survives_at_the_document(
        self, text: str
    ) -> None:
        problems = problems_in_text(text)

        assert [problem.path for problem in problems] == ["document"]
        assert matches(problems[0].message, NESTING_LIMIT_MESSAGE)

    def test_serves_the_next_document_after_the_decoder_gave_up(self) -> None:
        loader = ConfigLoader()

        with pytest.raises(ConfigError):
            loader.parse(DEEP_ARRAYS)
        config = loader.parse(json.dumps(document()))

        assert config.deployment == "example-dev"


NESTING_LEAVES = [
    pytest.param(1, id="number"),
    pytest.param(None, id="null"),
    pytest.param("text", id="string"),
    pytest.param([], id="empty-list"),
    pytest.param({}, id="empty-object"),
]


class TestNestingWithinTheLimit:
    @pytest.mark.parametrize("levels", [1, 16, 60])
    def test_leaves_a_value_nested_within_the_limit_to_the_shape_check(
        self, levels: int
    ) -> None:
        problems = problems_for(document(version=nested_lists(levels)))

        assert paths_of(problems) == ["version"]

    @pytest.mark.parametrize("leaf", NESTING_LEAVES)
    def test_accepts_a_value_at_the_deepest_level_below_the_limit(
        self, leaf: JsonValue
    ) -> None:
        problems = problems_for(document(version=nested_lists(62, leaf)))

        assert paths_of(problems) == ["version"]


class TestNestingBeyondTheLimit:
    @pytest.mark.parametrize("leaf", NESTING_LEAVES)
    @pytest.mark.parametrize("levels", [63, 64, 100])
    def test_reports_a_value_at_the_limit_or_deeper_at_the_document(
        self, levels: int, leaf: JsonValue
    ) -> None:
        problems = problems_for(document(version=nested_lists(levels, leaf)))

        assert [problem.path for problem in problems] == ["document"]
        assert matches(problems[0].message, NESTING_LIMIT_MESSAGE)


class TestNonAsciiCharactersInColumnTypes:
    @pytest.mark.parametrize(
        ("type_text", "ascii_twin"), NON_ASCII_TYPES_WITH_ASCII_TWINS
    )
    def test_rejects_the_type_at_its_own_column(
        self, type_text: str, ascii_twin: str
    ) -> None:
        problems = problems_for(
            document_with_table(
                columns=[column("sku", "string"), column("note", type_text)]
            )
        )

        assert paths_of(problems) == ["tables[0].columns[1].type"]

    @pytest.mark.parametrize(
        ("type_text", "ascii_twin"), NON_ASCII_TYPES_WITH_ASCII_TWINS
    )
    def test_accepts_the_ascii_twin_of_the_rejected_type(
        self, type_text: str, ascii_twin: str
    ) -> None:
        config = parse(document_with_table(columns=[column("note", ascii_twin)]))

        assert [item.type for item in present(config.tables[0].columns)] == [ascii_twin]


class TestBucketRuleInteractions:
    @pytest.mark.parametrize(
        "bucket",
        [
            *FORMERLY_PATTERN_REJECTED_BUCKETS,
            *RULE_REJECTED_BUCKETS,
            *BUCKETS_FAILING_SHAPE_AND_RULE,
        ],
    )
    def test_reports_an_invalid_bucket_once_at_the_bucket_root(
        self, bucket: str
    ) -> None:
        (problem,) = problems_for(document_with_table(location=f"s3://{bucket}/"))

        assert problem.path == "tables[0].location"
        assert problem.message.startswith(invalid_bucket_message_start(bucket))

    @pytest.mark.parametrize("bucket", BUCKETS_FAILING_SHAPE_AND_RULE)
    def test_names_a_bucket_failing_the_former_shape_and_the_rule_once(
        self, bucket: str
    ) -> None:
        (problem,) = problems_for(
            document_with_table(location=f"s3://{bucket}/lake/inventory/")
        )

        assert problem.path == "tables[0].location"
        assert problem.message.startswith(invalid_bucket_message_start(bucket))

    @pytest.mark.parametrize("location", SHAPE_INVALID_LOCATIONS_IN_AN_INVALID_BUCKET)
    def test_leaves_a_shape_invalid_location_to_the_shape_check(
        self, location: str
    ) -> None:
        (problem,) = problems_for(document_with_table(location=location))

        assert problem.path == "tables[0].location"
        assert matches(problem.message, PATTERN_MISMATCH)
        assert not matches(problem.message, r"bucket")

    def test_reports_an_invalid_bucket_beside_a_problem_in_another_table(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", LAKE + "a/", format={"type": "orc"}),
                table_at("rates", "s3://my.-bucket/lake/b/"),
            )
        )

        assert paths_of(problems) == ["tables[0].format", "tables[1].location"]
        assert reported(problems, "tables[1].location", r"'my\.-bucket'")

    @pytest.mark.parametrize("bucket", FORMERLY_PATTERN_REJECTED_BUCKETS)
    def test_reports_a_formerly_rejected_bucket_beside_a_problem_in_another_table(
        self, bucket: str
    ) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", LAKE + "a/", format={"type": "orc"}),
                table_at("rates", f"s3://{bucket}/lake/b/"),
            )
        )

        assert paths_of(problems) == ["tables[0].format", "tables[1].location"]
        assert reported(problems, "tables[1].location", re.escape(f"bucket {bucket!r}"))

    def test_reports_a_pattern_problem_and_a_bucket_problem_in_separate_tables(
        self,
    ) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", "s3://example-lake/lake/a"),
                table_at("rates", "s3://Example-Lake/lake/b/"),
            )
        )

        messages = {problem.path: problem.message for problem in problems}
        assert sorted(messages) == ["tables[0].location", "tables[1].location"]
        assert matches(messages["tables[0].location"], PATTERN_MISMATCH)
        assert messages["tables[1].location"].startswith(
            invalid_bucket_message_start("Example-Lake")
        )

    def test_reports_no_overlap_between_locations_in_an_invalid_bucket(self) -> None:
        problems = problems_for(
            document_with_tables(
                table_at("inventory", "s3://example..lake/"),
                table_at("rates", "s3://example..lake/lake/rates/"),
            )
        )

        assert paths_of(problems) == ["tables[0].location", "tables[1].location"]
        assert not any(matches(problem.message, r"overlap") for problem in problems)


class TestIntegrityNextToOtherSettings:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("mode", INTEGRITY_MODES)
    def test_reports_only_the_other_problem_beside_a_valid_integrity(
        self, build: Callable[..., dict[str, object]], scope: str, mode: str
    ) -> None:
        problems = problems_for(build(integrity=mode, removalGraceSeconds=-1))

        assert paths_of(problems) == [f"{scope}.removalGraceSeconds"]

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("mode", INTEGRITY_MODES)
    @pytest.mark.parametrize("key", ["bogus", "Integrity", "integrity_mode"])
    def test_reports_only_the_unknown_key_beside_a_valid_integrity(
        self, build: Callable[..., dict[str, object]], scope: str, mode: str, key: str
    ) -> None:
        problems = problems_for(build(integrity=mode, **{key: "etag"}))

        assert paths_of(problems) == [f"{scope}.{key}"]
        assert matches(problems[0].message, UNKNOWN_KEY)

    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    def test_reports_an_invalid_integrity_and_the_other_problem_together(
        self, build: Callable[..., dict[str, object]], scope: str
    ) -> None:
        problems = problems_for(build(integrity="md5", removalGraceSeconds=-1))

        assert paths_of(problems) == [
            f"{scope}.integrity",
            f"{scope}.removalGraceSeconds",
        ]

    @pytest.mark.parametrize("mode", INTEGRITY_MODES)
    def test_leaves_a_shadow_table_without_a_database_to_the_shadow_rule(
        self, mode: str
    ) -> None:
        problems = problems_for(document_with_table(mode="shadow", integrity=mode))

        assert paths_of(problems) == ["tables[0].database"]

    @pytest.mark.parametrize("mode", INTEGRITY_MODES)
    def test_leaves_a_csv_table_without_columns_to_the_csv_rule(
        self, mode: str
    ) -> None:
        problems = problems_for(
            document_with_tables(without(csv_table(integrity=mode), "columns"))
        )

        assert paths_of(problems) == ["tables[0].columns"]


class TestProblemDeterminism:
    def test_reports_each_independent_rule_violation_exactly_once(self) -> None:
        problems = problems_for(document_with_a_problem_of_every_rule())

        assert Counter(problem.path for problem in problems) == Counter(
            violation.path for violation in RULE_VIOLATIONS
        )

    @pytest.mark.parametrize("repaired", RULE_VIOLATIONS, ids=rule_violation_path)
    def test_keeps_every_other_violation_reported_when_one_is_repaired(
        self, repaired: RuleViolation
    ) -> None:
        content: JsonValue = json.loads(
            json.dumps(document_with_a_problem_of_every_rule())
        )

        problems = problems_for(
            replaced_at(content, repaired.repaired_at, repaired.repaired_to)
        )

        assert Counter(problem.path for problem in problems) == Counter(
            violation.path for violation in RULE_VIOLATIONS if violation != repaired
        )

    @pytest.mark.parametrize(
        "build",
        [document_with_shape_problems, document_with_a_problem_of_every_rule],
        ids=["shape-problems", "rule-problems"],
    )
    def test_lists_the_same_problems_in_the_same_order_on_every_parse(
        self, build: Callable[[], dict[str, object]]
    ) -> None:
        text = json.dumps(build())

        assert problems_in_text(text) == problems_in_text(text)

    @pytest.mark.parametrize(
        "build",
        [document_with_shape_problems, document_with_a_problem_of_every_rule],
        ids=["shape-problems", "rule-problems"],
    )
    def test_lists_the_same_problems_whatever_the_key_order_in_the_text(
        self, build: Callable[[], dict[str, object]]
    ) -> None:
        content: JsonValue = json.loads(json.dumps(build()))

        assert set(problems_for(with_reversed_keys(content))) == set(
            problems_for(content)
        )

    @pytest.mark.parametrize(
        "build",
        [document_with_shape_problems, document_with_a_problem_of_every_rule],
        ids=["shape-problems", "rule-problems"],
    )
    def test_lists_no_problem_twice(
        self, build: Callable[[], dict[str, object]]
    ) -> None:
        problems = problems_for(build())

        assert len(set(problems)) == len(problems)


class TestLoneSurrogates:
    @pytest.mark.parametrize("location", EXAMPLE_LOCATIONS, ids=location_id)
    def test_reports_readable_problems_or_accepts_a_lone_surrogate_anywhere(
        self, location: JsonLocation
    ) -> None:
        text = json.dumps(replaced_at(EXAMPLE_CONTENT, location, LONE_SURROGATE_TEXT))

        error = config_error_of(text)

        if error is None:
            return
        assert error.problems
        assert all(
            problem.path and problem.message.strip() for problem in error.problems
        )


class TestPartitionPatternsTheCompilerCannotBuild:
    @pytest.mark.parametrize(("build", "scope"), SETTING_SCOPES)
    @pytest.mark.parametrize("pattern", PATTERNS_THE_COMPILER_CANNOT_BUILD)
    def test_reports_the_pattern_instead_of_failing_with_a_compiler_error(
        self, build: Callable[..., dict[str, object]], scope: str, pattern: str
    ) -> None:
        problems = problems_for(
            build(partitionKeys=[partition_key("dt", "dt={value}", pattern=pattern)])
        )

        assert paths_of(problems) == [f"{scope}.partitionKeys[0].pattern"]
