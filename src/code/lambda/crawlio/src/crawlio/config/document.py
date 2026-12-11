import re
from collections import Counter
from collections.abc import Hashable
from datetime import timedelta
from functools import cache
from typing import Annotated, Literal
from zoneinfo import available_timezones

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    Strict,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
)
from pydantic.alias_generators import to_camel
from pydantic_core import InitErrorDetails, PydanticCustomError

from crawlio.config.patterns import (
    DEPLOYMENT_PATTERN,
    GLUE_NAME_PATTERN,
    PARTITION_SEGMENT_PATTERN,
    RELATIVE_GLOB_PATTERN,
    S3_PREFIX_PATTERN,
    SINGLE_LINE_PATTERN,
)
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.evolution import APPLICABLE_KINDS, EvolutionPreset
from crawlio.domain.file_format import PARQUET_TRAILER_BYTES, CsvFormat
from crawlio.domain.hive_types import HiveTypeParser
from crawlio.domain.layout import (
    S3_SCHEME,
    VALUE_PLACEHOLDER,
    PartitionKey,
    is_valid_bucket_name,
)
from crawlio.domain.reader_compatibility import Reader
from crawlio.domain.retention import MAXIMUM_RECONCILE_LOOKBACK
from crawlio.domain.schema import is_blank

SUPPORTED_VERSION = 1
UNNAMED_PARTITION_KEY = "<unnamed>"
APPLICABLE_CHANGE_KIND_NAMES = frozenset(kind.config_name for kind in APPLICABLE_KINDS)
READER_NAMES = tuple(reader.value for reader in Reader)
INTEGRITY_NAMES = tuple(mode.value for mode in IntegrityMode)
PLACEHOLDER_TIME_ZONES = frozenset({"Factory", "localtime", "posixrules"})
SECONDS_PER_DAY = 24 * 60 * 60
MAXIMUM_REMOVAL_GRACE_DAYS = 30
MAXIMUM_REMOVAL_GRACE_SECONDS = MAXIMUM_REMOVAL_GRACE_DAYS * SECONDS_PER_DAY
MAXIMUM_LOOKBACK_HOURS = MAXIMUM_RECONCILE_LOOKBACK // timedelta(hours=1)

Mode = Literal["active", "shadow"]
Compression = Literal["none", "gzip"]
EventName = Literal[
    "PartitionAvailable",
    "SchemaChanged",
    "SchemaChangeProposed",
    "SchemaQuarantined",
    "ObjectRejected",
    "PartitionEmptyCandidate",
    "PartitionRemoved",
    "LayoutViolation",
]
Origin = Literal["notification", "reconcile", "operator"]
ChangeKindName = Literal[
    "columnAdded",
    "fieldAdded",
    "typeWidened",
    "typeNarrowerInFile",
    "typeConflict",
    "positionMismatch",
    "columnMissing",
    "fieldMissing",
    "fieldCaseMismatch",
]
ActionName = Literal["apply", "propose", "quarantine", "ignore"]


@cache
def geographic_time_zones() -> frozenset[str]:
    return frozenset(available_timezones()) - PLACEHOLDER_TIME_ZONES


def reject_null[Value](value: Value) -> Value:
    if value is None:
        raise ValueError("must not be null")

    return value


def integral_double_as_int(number: object) -> object:
    if isinstance(number, float) and number.is_integer():
        return int(number)

    return number


def require_supported_version(version: int) -> int:
    if version != SUPPORTED_VERSION:
        raise ValueError(f"version must be {SUPPORTED_VERSION}")

    return version


def require_time_zone(name: str) -> str:
    if name not in geographic_time_zones():
        raise ValueError(f"unknown IANA time zone {name!r}")

    return name


def require_evolution_preset(name: str) -> str:
    preset_names = [preset.value for preset in EvolutionPreset]
    if name not in preset_names:
        raise ValueError(
            f"unknown evolution preset {name!r}, expected one of "
            f"{', '.join(preset_names)}"
        )

    return name


def require_reader_name(name: str) -> str:
    if name not in READER_NAMES:
        raise ValueError(
            f"unknown reader {name!r}, expected one of {', '.join(READER_NAMES)}"
        )

    return name


def require_integrity_name(name: str) -> str:
    if name not in INTEGRITY_NAMES:
        raise ValueError(
            f"unknown integrity mode {name!r}, expected one of "
            f"{', '.join(INTEGRITY_NAMES)}"
        )

    return name


def require_valid_bucket(location: str) -> str:
    bucket = location.removeprefix(S3_SCHEME).partition("/")[0]
    if not is_valid_bucket_name(bucket):
        raise ValueError(
            f"bucket {bucket!r} is not a valid S3 bucket name: expected 3-63 "
            "characters of a-z, 0-9, dot and hyphen, no adjacent dots, no dot "
            "next to a hyphen, no IP-address shape, and none of the reserved "
            "prefixes or suffixes"
        )

    return location


def require_unknown_reader_alone(names: tuple[str, ...]) -> tuple[str, ...]:
    if Reader.UNKNOWN in names and len(names) > 1:
        raise ValueError(
            f"{Reader.UNKNOWN.value} cannot be combined with named readers"
        )

    return names


def is_single_line(text: str) -> bool:
    return re.fullmatch(SINGLE_LINE_PATTERN, text) is not None


def require_single_line_character(text: str, subject: str) -> str:
    if len(text) != 1 or not is_single_line(text):
        raise ValueError(
            f"{subject} must be one character other than a line break: {text!r}"
        )

    return text


def require_delimiter_character(delimiter: str) -> str:
    return require_single_line_character(delimiter, "delimiter")


def require_quote_character(quote_char: str) -> str:
    return require_single_line_character(quote_char, "quote character")


def require_partition_segment(segment: str) -> str:
    if re.search(PARTITION_SEGMENT_PATTERN, segment) is None:
        raise ValueError(
            f"segment must be one path segment containing {VALUE_PLACEHOLDER} "
            "exactly once"
        )

    return segment


def require_not_blank(text: str) -> str:
    if is_blank(text):
        raise ValueError("must not be blank")

    return text


def require_hive_type(type_text: str) -> str:
    HiveTypeParser().parse(type_text)

    return type_text


def require_entries[Entry](entries: tuple[Entry, ...]) -> tuple[Entry, ...]:
    if not entries:
        raise ValueError("must have at least 1 entry")

    return entries


def require_distinct_entries[Entry: Hashable](
    entries: tuple[Entry, ...],
) -> tuple[Entry, ...]:
    duplicates = [entry for entry, count in Counter(entries).items() if count > 1]
    if duplicates:
        raise ValueError(
            f"duplicate entries: {', '.join(repr(entry) for entry in duplicates)}"
        )

    return entries


def inapplicable_override(kind: str, action: str) -> InitErrorDetails:
    return InitErrorDetails(
        type=PydanticCustomError(
            "apply_not_allowed",
            "apply is only allowed for {allowed}",
            {"allowed": ", ".join(sorted(APPLICABLE_CHANGE_KIND_NAMES))},
        ),
        loc=(kind,),
        input=action,
    )


type NotNull[Value] = Annotated[Value, BeforeValidator(reject_null)]
type Omittable[Value] = NotNull[Value | None]

JsonInteger = Annotated[int, BeforeValidator(integral_double_as_int)]
PositiveInteger = Annotated[JsonInteger, Field(ge=1)]
RemovalGraceSeconds = Annotated[
    JsonInteger, Field(ge=0, le=MAXIMUM_REMOVAL_GRACE_SECONDS)
]
LookbackHours = Annotated[JsonInteger, Field(ge=1, le=MAXIMUM_LOOKBACK_HOURS)]
ParquetTailBytes = Annotated[JsonInteger, Field(ge=PARQUET_TRAILER_BYTES)]
SupportedVersion = Annotated[JsonInteger, AfterValidator(require_supported_version)]

GlueName = Annotated[str, StringConstraints(pattern=GLUE_NAME_PATTERN)]
DeploymentName = Annotated[str, StringConstraints(pattern=DEPLOYMENT_PATTERN)]
TableLocation = Annotated[
    str,
    StringConstraints(pattern=S3_PREFIX_PATTERN),
    AfterValidator(require_valid_bucket),
]
ExcludeGlob = Annotated[
    str, StringConstraints(min_length=1, pattern=RELATIVE_GLOB_PATTERN)
]
NonEmptyText = Annotated[str, StringConstraints(min_length=1)]
NotBlankText = Annotated[str, AfterValidator(require_not_blank)]
PartitionSegment = Annotated[str, AfterValidator(require_partition_segment)]
TimeZoneName = Annotated[str, AfterValidator(require_time_zone)]
EvolutionPresetName = Annotated[str, AfterValidator(require_evolution_preset)]
ReaderName = Annotated[str, AfterValidator(require_reader_name)]
IntegrityName = Annotated[str, AfterValidator(require_integrity_name)]
DelimiterCharacter = Annotated[str, AfterValidator(require_delimiter_character)]
QuoteCharacter = Annotated[str, AfterValidator(require_quote_character)]
HiveTypeText = Annotated[str, AfterValidator(require_hive_type)]
ChangeOverrides = dict[ChangeKindName, NotNull[ActionName]]
type Entries[Item] = Annotated[tuple[Item, ...], Strict(False)]
type RequiredEntries[Item] = Annotated[
    tuple[Item, ...], Strict(False), AfterValidator(require_entries)
]
type DistinctEntries[Item: Hashable] = Annotated[
    tuple[Item, ...],
    Strict(False),
    AfterValidator(require_entries),
    AfterValidator(require_distinct_entries),
]
type ReaderNames = Annotated[
    DistinctEntries[ReaderName], AfterValidator(require_unknown_reader_alone)
]


class ConfigModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, extra="forbid", frozen=True, strict=True
    )


class PartitionKeyConfig(ConfigModel):
    name: GlueName
    segment: PartitionSegment
    pattern: Omittable[NonEmptyText] = None

    @field_validator("pattern")
    @classmethod
    def validate_pattern(cls, pattern: str | None, info: ValidationInfo) -> str | None:
        PartitionKey(
            info.data.get("name", UNNAMED_PARTITION_KEY), VALUE_PLACEHOLDER, pattern
        )

        return pattern


class PartitionIndexConfig(ConfigModel):
    name: NotNull[NonEmptyText]


class EvolutionConfig(ConfigModel):
    preset: Omittable[EvolutionPresetName] = None
    overrides: Omittable[ChangeOverrides] = None
    bootstrap: Omittable[bool] = None

    @field_validator("overrides")
    @classmethod
    def validate_applicable_overrides(
        cls, overrides: ChangeOverrides
    ) -> ChangeOverrides:
        problems = [
            inapplicable_override(kind, action)
            for kind, action in overrides.items()
            if action == "apply" and kind not in APPLICABLE_CHANGE_KIND_NAMES
        ]
        if problems:
            raise ValidationError.from_exception_data(cls.__name__, problems)

        return overrides


class CompatibilityConfig(ConfigModel):
    readers: Omittable[ReaderNames] = None


class InspectionConfig(ConfigModel):
    parquet_tail_bytes: Omittable[ParquetTailBytes] = None
    text_head_bytes: Omittable[PositiveInteger] = None
    exact_count_max_bytes: Omittable[PositiveInteger] = None


class ReconcileConfig(ConfigModel):
    lookback_hours: Omittable[LookbackHours] = None


class ColumnConfig(ConfigModel):
    name: NotBlankText
    type: HiveTypeText


class ParquetFormatConfig(ConfigModel):
    type: Literal["parquet"]


class CsvFormatConfig(ConfigModel):
    type: Literal["csv"]
    delimiter: NotNull[DelimiterCharacter] = ","
    header_lines: NotNull[JsonInteger] = 1
    quote_char: QuoteCharacter | None = None
    compression: NotNull[Compression] = "none"

    @field_validator("header_lines")
    @classmethod
    def validate_header_lines(cls, header_lines: int) -> int:
        CsvFormat(header_lines=header_lines)

        return header_lines

    @field_validator("quote_char")
    @classmethod
    def validate_quote_char_differs_from_delimiter(
        cls, quote_char: str | None, info: ValidationInfo
    ) -> str | None:
        if "delimiter" in info.data:
            CsvFormat(delimiter=info.data["delimiter"], quote_char=quote_char)

        return quote_char


class JsonFormatConfig(ConfigModel):
    type: Literal["json"]
    compression: NotNull[Compression] = "none"


FormatConfig = Annotated[
    ParquetFormatConfig | CsvFormatConfig | JsonFormatConfig,
    Field(discriminator="type"),
]


class SinkFilterConfig(ConfigModel):
    events: Omittable[DistinctEntries[EventName]] = None
    origins: Omittable[DistinctEntries[Origin]] = None
    modes: Omittable[DistinctEntries[Mode]] = None


class LogSinkConfig(ConfigModel):
    type: Literal["log"]
    filter: Omittable[SinkFilterConfig] = None


class EventBridgeSinkConfig(ConfigModel):
    type: Literal["eventbridge"]
    bus_name: NotNull[NotBlankText]
    filter: Omittable[SinkFilterConfig] = None


SinkConfig = Annotated[
    LogSinkConfig | EventBridgeSinkConfig, Field(discriminator="type")
]
DEFAULT_SINKS = (LogSinkConfig(type="log"),)


class SettingsConfig(ConfigModel):
    mode: Omittable[Mode] = None
    timezone: Omittable[TimeZoneName] = None
    partition_keys: Omittable[Entries[PartitionKeyConfig]] = None
    partition_index: Omittable[PartitionIndexConfig] = None
    evolution: Omittable[EvolutionConfig] = None
    compatibility: Omittable[CompatibilityConfig] = None
    inspection: Omittable[InspectionConfig] = None
    removal_grace_seconds: Omittable[RemovalGraceSeconds] = None
    reconcile: Omittable[ReconcileConfig] = None
    integrity: Omittable[IntegrityName] = None


class DefaultsConfig(SettingsConfig):
    database: NotNull[GlueName]


class TableConfig(SettingsConfig):
    name: GlueName
    location: TableLocation
    format: FormatConfig
    database: Omittable[GlueName] = None
    columns: Omittable[RequiredEntries[ColumnConfig]] = None
    exclude: Omittable[Entries[ExcludeGlob]] = None


class CrawlioConfig(ConfigModel):
    version: SupportedVersion
    deployment: DeploymentName
    defaults: DefaultsConfig
    tables: RequiredEntries[TableConfig]
    sinks: NotNull[Entries[SinkConfig]] = DEFAULT_SINKS
