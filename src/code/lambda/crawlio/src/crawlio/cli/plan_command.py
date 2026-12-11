import argparse
from typing import ClassVar

from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.command import Command, CommandReport
from crawlio.cli.environment import CliEnvironment
from crawlio.cli.item_lines import CountLine, PlanLine
from crawlio.cli.table_request import TableRequest
from crawlio.domain.reconcile_plan import ReconcileAction

ACTION_COUNTS = CountLine(ReconcileAction)


class PlanCommand(Command):
    name: ClassVar[str] = "plan"

    def __init__(self, request: TableRequest) -> None:
        self._request = request

    def run(self, environment: CliEnvironment) -> CommandReport:
        planned = self._request.plan(environment, apply=False)
        item_lines = [PlanLine(item).text() for item in planned.items]
        summary = ACTION_COUNTS.text([item.action for item in planned.items])

        return CommandReport(
            (*item_lines, summary),
            details={"items": [item.to_dict() for item in planned.items]},
            has_violation=planned.has_violation,
        )


class PlanDefinition:
    name = PlanCommand.name
    summary = "list what reconcile would repair for one table"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        TableRequest.add_arguments(parser)

    def command_for(self, arguments: ParsedArguments) -> Command:
        return PlanCommand(TableRequest.from_arguments(arguments))
