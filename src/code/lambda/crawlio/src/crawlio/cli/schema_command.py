import argparse
from dataclasses import replace
from typing import ClassVar

from crawlio.application.schema_refresh import RefreshSource
from crawlio.cli.arguments import CommandGroup, ParsedArguments
from crawlio.cli.command import Command, CommandReport, Refusal
from crawlio.cli.environment import CliEnvironment
from crawlio.cli.readmission_lines import PlannedReadmission
from crawlio.cli.readmitting_refresh import ReadmittingRefresh, RefusedAfterResume
from crawlio.cli.refresh_source import RefreshSourceFlags
from crawlio.cli.table_request import TableTarget
from crawlio.domain.identity import TableRef
from crawlio.handlers.runtime import CrawlioRuntime

GROUP_NAME = "schema"
REFRESH_NAME = "refresh"


class SchemaRefreshCommand(Command):
    name: ClassVar[str] = f"{GROUP_NAME} {REFRESH_NAME}"

    def __init__(
        self,
        target: TableTarget,
        source: RefreshSourceFlags,
        apply: bool,
        readmit: bool,
    ) -> None:
        self._target = target
        self._source = source
        self._apply = apply
        self._readmit = readmit

    def run(self, environment: CliEnvironment) -> CommandReport:
        source = self._source.source()
        runtime = self._target.runtime(environment, self._apply)
        if not self._apply:
            return self._planned(runtime, source)

        return self._applied(runtime, source, environment.correlation_id())

    @property
    def _table(self) -> TableRef:
        return self._target.table.ref

    def refusal_for(self, error: Exception) -> Refusal:
        if not isinstance(error, RefusedAfterResume):
            return super().refusal_for(error)

        return replace(
            Refusal.of(self.name, error.refusal),
            report_lines=error.resumed.lines(),
            details={"resumed": error.resumed.to_list()},
        )

    def _planned(self, runtime: CrawlioRuntime, source: RefreshSource) -> CommandReport:
        plan = runtime.refresh.plan(self._table, source)
        if not self._readmit:
            return CommandReport(plan.lines())
        planned = PlannedReadmission(runtime.readmission.plan(self._table))

        return CommandReport(
            (*plan.lines(), *planned.lines()),
            details={"wouldReadmit": planned.uris()},
        )

    def _applied(
        self, runtime: CrawlioRuntime, source: RefreshSource, correlation_id: str
    ) -> CommandReport:
        if self._readmit:
            return ReadmittingRefresh(runtime, self._table).apply(
                source, correlation_id
            )
        result = runtime.refresh.apply(self._table, source, correlation_id)

        return CommandReport(
            result.lines(),
            applied=True,
            details={"decision": result.decision.value},
        )


class SchemaRefreshDefinition:
    name = REFRESH_NAME
    summary = "merge the schema of existing files into one table"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        TableTarget.add_arguments(parser)
        RefreshSourceFlags.add_arguments(parser)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="write the merged schema instead of only reporting the refresh",
        )
        parser.add_argument(
            "--readmit",
            action="store_true",
            help="retry the quarantined objects of the table after the refresh",
        )

    def command_for(self, arguments: ParsedArguments) -> Command:
        return SchemaRefreshCommand(
            TableTarget.from_arguments(arguments),
            RefreshSourceFlags.from_arguments(arguments),
            arguments.apply,
            arguments.readmit,
        )


SCHEMA_GROUP = CommandGroup(
    GROUP_NAME, "manage the schema of a catalog table", (SchemaRefreshDefinition(),)
)
