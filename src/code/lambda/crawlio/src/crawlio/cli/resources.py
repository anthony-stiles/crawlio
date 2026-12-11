from collections.abc import Mapping
from dataclasses import dataclass

from crawlio.domain.layout import S3Location
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
    TABLE_NAME_PATTERN,
)

ERROR_HEADER = "invalid crawlio resources:"


class CliResourcesError(ValueError):
    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__("\n".join((ERROR_HEADER, *problems)))
        self.problems = problems


class _ResourceReader:
    def __init__(self, environment: Mapping[str, str]) -> None:
        self._environment = environment
        self.problems: list[str] = []

    def table_name(self, variable: str, flag: str | None) -> str | None:
        name = self._required_text(variable, flag)
        if name is None or TABLE_NAME_PATTERN.fullmatch(name):
            return name
        self._reject(variable, "must be 3 to 255 of A-Z a-z 0-9 _ . -", name)

        return None

    def archive(self, flag: str | None) -> S3Location | None:
        uri = self._required_text(ARCHIVE_URI_VARIABLE, flag)
        if uri is None:
            return None
        try:
            return S3Location.parse(uri)
        except ValueError:
            self._reject(ARCHIVE_URI_VARIABLE, "must be s3://bucket/prefix/", uri)

        return None

    def _required_text(self, variable: str, flag: str | None) -> str | None:
        text = self._environment.get(variable, "") if flag is None else flag
        if text.strip():
            return text
        self.problems.append(f"{variable} is required")

        return None

    def _reject(self, variable: str, expectation: str, value: str) -> None:
        self.problems.append(f"{variable} {expectation}, got {value!r}")


@dataclass(frozen=True, slots=True)
class CliResources:
    state_table: str
    objects_table: str
    archive: S3Location

    @classmethod
    def resolve(
        cls,
        environment: Mapping[str, str],
        state_table: str | None,
        objects_table: str | None,
        archive: str | None,
    ) -> CliResources:
        reader = _ResourceReader(environment)
        resolved_state_table = reader.table_name(STATE_TABLE_VARIABLE, state_table)
        resolved_objects_table = reader.table_name(
            OBJECTS_TABLE_VARIABLE, objects_table
        )
        resolved_archive = reader.archive(archive)
        if (
            resolved_state_table is None
            or resolved_objects_table is None
            or resolved_archive is None
        ):
            raise CliResourcesError(tuple(reader.problems))

        return cls(resolved_state_table, resolved_objects_table, resolved_archive)
