import argparse
from typing import ClassVar

from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.command import Command, CommandReport
from crawlio.cli.environment import CliEnvironment
from crawlio.cli.run_correlation import RunCorrelation
from crawlio.cli.scope_selection import ScopeSelection
from crawlio.cli.table_reconciliation import TableReconciliation
from crawlio.cli.table_request import RuntimeTarget
from crawlio.cli.table_selection import TableSelection, TableSelectionFlags


class ReconcileCommand(Command):
    name: ClassVar[str] = "reconcile"

    def __init__(
        self,
        target: RuntimeTarget,
        tables: TableSelection,
        scope: ScopeSelection,
        apply: bool,
    ) -> None:
        self._target = target
        self._tables = tables
        self._scope = scope
        self._apply = apply

    def run(self, environment: CliEnvironment) -> CommandReport:
        runtime = self._target.runtime(environment, self._apply)
        reconciliation = TableReconciliation(
            runtime, self._scope, self._apply, RunCorrelation(environment)
        )
        reconciled = [
            reconciliation.run(contract)
            for contract in self._tables.contracts_in(runtime)
        ]

        return self._tables.report(reconciled, self._apply)


class ReconcileDefinition:
    name = ReconcileCommand.name
    summary = "repair the partitions of one or every table, as a dry run unless --apply"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        RuntimeTarget.add_arguments(parser)
        TableSelectionFlags.add_arguments(parser, "reconcile")
        ScopeSelection.add_arguments(parser)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="write the repairs instead of only reporting them",
        )

    def command_for(self, arguments: ParsedArguments) -> Command:
        return ReconcileCommand(
            RuntimeTarget.from_arguments(arguments),
            TableSelectionFlags.selection_from(arguments),
            ScopeSelection.from_arguments(arguments),
            arguments.apply,
        )
