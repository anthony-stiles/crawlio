import argparse
from dataclasses import dataclass

from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.environment import CliEnvironment, CliResources
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
)


@dataclass(frozen=True, slots=True)
class ResourceFlags:
    state_table: str | None
    objects_table: str | None
    archive: str | None

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--state-table",
            help=f"partition state table (default: ${STATE_TABLE_VARIABLE})",
        )
        parser.add_argument(
            "--objects-table",
            help=f"object receipts table (default: ${OBJECTS_TABLE_VARIABLE})",
        )
        parser.add_argument(
            "--archive",
            help=f"schema archive, s3://bucket/prefix/ (default: ${ARCHIVE_URI_VARIABLE})",
        )

    @classmethod
    def from_arguments(cls, arguments: ParsedArguments) -> ResourceFlags:
        return cls(arguments.state_table, arguments.objects_table, arguments.archive)

    def resolve(self, environment: CliEnvironment) -> CliResources:
        return environment.resources(self.state_table, self.objects_table, self.archive)
