import argparse
from typing import ClassVar

from crawlio.application.rollback import RollbackPlan, RollbackService
from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.command import Command, CommandReport
from crawlio.cli.environment import CliEnvironment
from crawlio.cli.table_request import TableTarget


class RollbackCommand(Command):
    name: ClassVar[str] = "rollback"

    def __init__(self, target: TableTarget, change_id: str, apply: bool) -> None:
        self._target = target
        self._change_id = change_id
        self._apply = apply

    def run(self, environment: CliEnvironment) -> CommandReport:
        service = self._target.runtime(environment, self._apply).rollback
        plan = self._carry_out(service, environment)

        return CommandReport(plan.lines(), applied=self._apply)

    def _carry_out(
        self, service: RollbackService, environment: CliEnvironment
    ) -> RollbackPlan:
        table = self._target.table.ref
        if self._apply:
            return service.apply(table, self._change_id, environment.correlation_id())

        return service.plan(table, self._change_id)


class RollbackDefinition:
    name = RollbackCommand.name
    summary = "restore the table schema from before one change"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        TableTarget.add_arguments(parser)
        parser.add_argument(
            "--change",
            dest="change_id",
            required=True,
            help="id of the applied change to roll back",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="restore the schema instead of only reporting the rollback",
        )

    def command_for(self, arguments: ParsedArguments) -> Command:
        return RollbackCommand(
            TableTarget.from_arguments(arguments),
            arguments.change_id,
            arguments.apply,
        )
