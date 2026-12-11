import argparse
from typing import ClassVar

from crawlio.application.versions import (
    VersionPruneError,
    VersionPrunePlan,
    VersionPruner,
)
from crawlio.cli.argument_types import (
    DatabaseNameArgument,
    S3LocationArgument,
    TableNameArgument,
)
from crawlio.cli.arguments import CommandGroup, ParsedArguments
from crawlio.cli.command import Command, CommandReport
from crawlio.cli.environment import CliEnvironment
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location

GROUP_NAME = "versions"
PRUNE_NAME = "prune"


class VersionsPruneCommand(Command):
    name: ClassVar[str] = f"{GROUP_NAME} {PRUNE_NAME}"

    def __init__(
        self, table: TableRef, keep: int, export: S3Location, apply: bool
    ) -> None:
        self._table = table
        self._keep = keep
        self._export = export
        self._apply = apply

    def run(self, environment: CliEnvironment) -> CommandReport:
        pruner = VersionPruner(
            environment.table_versions(), environment.export_archive(self._export)
        )
        plan = self._carry_out(pruner)
        self._require_versions(plan)

        return CommandReport(plan.lines(), applied=self._apply)

    def _carry_out(self, pruner: VersionPruner) -> VersionPrunePlan:
        if self._apply:
            return pruner.apply(self._table, self._keep)

        return pruner.plan(self._table, self._keep)

    def _require_versions(self, plan: VersionPrunePlan) -> None:
        if not (plan.keep or plan.prune):
            raise VersionPruneError(
                f"table {self._table.qualified_name} has no versions"
            )


class VersionsPruneDefinition:
    name = PRUNE_NAME
    summary = "export, then delete, the old versions of one table"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--database",
            type=DatabaseNameArgument(),
            required=True,
            help="database of the table",
        )
        parser.add_argument(
            "--table",
            dest="table_name",
            metavar="TABLE",
            type=TableNameArgument(),
            required=True,
            help="table to prune, without its database",
        )
        parser.add_argument(
            "--keep",
            type=int,
            required=True,
            help=f"newest versions to keep, at least {VersionPruner.MINIMUM_KEEP}",
        )
        parser.add_argument(
            "--export",
            type=S3LocationArgument(),
            required=True,
            help="where the pruned versions are exported: s3://bucket/prefix/",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="export and delete the old versions instead of only listing them",
        )

    def command_for(self, arguments: ParsedArguments) -> Command:
        return VersionsPruneCommand(
            TableRef(arguments.database, arguments.table_name),
            arguments.keep,
            arguments.export,
            arguments.apply,
        )


VERSIONS_GROUP = CommandGroup(
    GROUP_NAME, "manage the versions of a catalog table", (VersionsPruneDefinition(),)
)
