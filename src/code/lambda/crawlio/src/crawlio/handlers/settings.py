import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from crawlio.domain.identity import IdentityError, ObjectKey
from crawlio.domain.layout import S3_SCHEME, S3Location

CONFIG_URI_VARIABLE = "CRAWLIO_CONFIG_URI"
STATE_TABLE_VARIABLE = "CRAWLIO_STATE_TABLE"
OBJECTS_TABLE_VARIABLE = "CRAWLIO_OBJECTS_TABLE"
ARCHIVE_URI_VARIABLE = "CRAWLIO_ARCHIVE_URI"
DRY_RUN_VARIABLE = "CRAWLIO_DRY_RUN"
LOG_LEVEL_VARIABLE = "CRAWLIO_LOG_LEVEL"

ERROR_HEADER = "invalid crawlio runtime environment:"
TABLE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.-]{3,255}", re.ASCII)


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


DRY_RUN_SPELLINGS = MappingProxyType({"true": True, "false": False})
LOG_LEVEL_SPELLINGS = MappingProxyType({level.lower(): level for level in LogLevel})


def _object_key_or_none(bucket: str, key: str) -> ObjectKey | None:
    if key.endswith("/"):
        return None
    try:
        return ObjectKey(bucket, key)
    except IdentityError:
        return None


class RuntimeSettingsError(ValueError):
    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__("\n".join((ERROR_HEADER, *problems)))
        self.problems = problems


class _EnvironmentReader:
    def __init__(self, environment: Mapping[str, str]) -> None:
        self._environment = environment
        self.problems: list[str] = []

    def config_location(self) -> ObjectKey | Path | None:
        uri = self._required_text(CONFIG_URI_VARIABLE)
        if uri is None:
            return None
        if uri.startswith(S3_SCHEME):
            return self._object_key(uri)

        return Path(uri)

    def table_name(self, variable: str) -> str | None:
        name = self._required_text(variable)
        if name is None or TABLE_NAME_PATTERN.fullmatch(name):
            return name
        self._reject(variable, "must be 3 to 255 of A-Z a-z 0-9 _ . -", name)

        return None

    def archive(self) -> S3Location | None:
        uri = self._required_text(ARCHIVE_URI_VARIABLE)
        if uri is None:
            return None
        try:
            return S3Location.parse(uri)
        except ValueError:
            self._reject(ARCHIVE_URI_VARIABLE, "must be s3://bucket/prefix/", uri)

        return None

    def dry_run(self) -> bool | None:
        return self._optional_choice(
            DRY_RUN_VARIABLE, DRY_RUN_SPELLINGS, False, "must be true or false"
        )

    def log_level(self) -> LogLevel | None:
        return self._optional_choice(
            LOG_LEVEL_VARIABLE,
            LOG_LEVEL_SPELLINGS,
            LogLevel.INFO,
            f"must be one of {', '.join(LogLevel)}",
        )

    def _object_key(self, uri: str) -> ObjectKey | None:
        bucket, _, key = uri.removeprefix(S3_SCHEME).partition("/")
        object_key = _object_key_or_none(bucket, key)
        if object_key is None:
            self._reject(CONFIG_URI_VARIABLE, "must be s3://bucket/key or a path", uri)

        return object_key

    def _required_text(self, variable: str) -> str | None:
        text = self._environment.get(variable, "")
        if text.strip():
            return text
        self.problems.append(f"{variable} is required")

        return None

    def _optional_choice[Choice](
        self,
        variable: str,
        choices: Mapping[str, Choice],
        default: Choice,
        expectation: str,
    ) -> Choice | None:
        spelling = self._environment.get(variable)
        if spelling is None:
            return default
        choice = choices.get(spelling.lower())
        if choice is None:
            self._reject(variable, expectation, spelling)

        return choice

    def _reject(self, variable: str, expectation: str, value: str) -> None:
        self.problems.append(f"{variable} {expectation}, got {value!r}")


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    config_location: ObjectKey | Path
    state_table: str
    objects_table: str
    archive: S3Location
    dry_run: bool
    log_level: LogLevel

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> RuntimeSettings:
        reader = _EnvironmentReader(environment)
        config_location = reader.config_location()
        state_table = reader.table_name(STATE_TABLE_VARIABLE)
        objects_table = reader.table_name(OBJECTS_TABLE_VARIABLE)
        archive = reader.archive()
        dry_run = reader.dry_run()
        log_level = reader.log_level()
        if (
            config_location is None
            or state_table is None
            or objects_table is None
            or archive is None
            or dry_run is None
            or log_level is None
        ):
            raise RuntimeSettingsError(tuple(reader.problems))

        return cls(
            config_location, state_table, objects_table, archive, dry_run, log_level
        )
