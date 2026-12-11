import argparse
from pathlib import Path
from typing import ClassVar

from crawlio.cli.argument_types import ConfigLocationArgument
from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.command import Command, CommandReport, Refusal
from crawlio.cli.environment import CliEnvironment
from crawlio.config.contracts import ContractBuilder
from crawlio.config.errors import ConfigError
from crawlio.domain.identity import ObjectKey


class ValidateCommand(Command):
    name: ClassVar[str] = "validate"

    def __init__(self, config: ObjectKey | Path) -> None:
        self._config = config

    def run(self, environment: CliEnvironment) -> CommandReport:
        config = environment.read_config(self._config)
        contracts = ContractBuilder().build(config)
        header = (
            f"config is valid: deployment {config.deployment}, {len(contracts)} tables"
        )
        tables = (
            f"  {contract.qualified_name} ({contract.mode.value})"
            for contract in contracts
        )

        return CommandReport((header, *tables))

    def refusal_for(self, error: Exception) -> Refusal:
        if not isinstance(error, ConfigError):
            return super().refusal_for(error)
        problems = error.problems

        return Refusal(
            type(error).__name__,
            str(error),
            tuple(f"{problem.path}: {problem.message}" for problem in problems),
            {
                "problems": [
                    {"location": problem.path, "message": problem.message}
                    for problem in problems
                ]
            },
        )


class ValidateDefinition:
    name = ValidateCommand.name
    summary = "check a crawlio config document and list its tables"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "config",
            type=ConfigLocationArgument(),
            help="config document: a file path or s3://bucket/key",
        )

    def command_for(self, arguments: ParsedArguments) -> Command:
        return ValidateCommand(arguments.config)
