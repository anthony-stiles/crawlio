import argparse
from typing import ClassVar

from crawlio.cli.arguments import CommandGroup, ParsedArguments
from crawlio.cli.command import Command, CommandReport
from crawlio.cli.comparison_report import ComparisonReport
from crawlio.cli.environment import CliEnvironment
from crawlio.cli.table_request import RuntimeTarget
from crawlio.cli.table_selection import ContractSelection, TableSelectionFlags

GROUP_NAME = "state"
COMPARE_NAME = "compare"


class StateCompareCommand(Command):
    name: ClassVar[str] = f"{GROUP_NAME} {COMPARE_NAME}"

    def __init__(self, target: RuntimeTarget, tables: ContractSelection) -> None:
        self._target = target
        self._tables = tables

    def run(self, environment: CliEnvironment) -> CommandReport:
        runtime = self._target.runtime(environment, apply=False)
        comparisons = tuple(
            runtime.comparison.compare(contract)
            for contract in self._tables.contracts_in(runtime)
        )

        return ComparisonReport(comparisons).to_command_report()


class StateCompareDefinition:
    name = COMPARE_NAME
    summary = "compare the catalog tables with what the state store recorded"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        RuntimeTarget.add_arguments(parser)
        TableSelectionFlags.add_arguments(parser, "compare")

    def command_for(self, arguments: ParsedArguments) -> Command:
        return StateCompareCommand(
            RuntimeTarget.from_arguments(arguments),
            TableSelectionFlags.selection_from(arguments),
        )


STATE_GROUP = CommandGroup(
    GROUP_NAME,
    "check the state store against the catalog",
    (StateCompareDefinition(),),
)
