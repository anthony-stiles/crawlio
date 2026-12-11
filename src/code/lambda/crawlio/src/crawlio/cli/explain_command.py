import argparse
from pathlib import Path
from typing import ClassVar

from crawlio.cli.argument_types import ConfigLocationArgument, ObjectUriArgument
from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.command import Command, CommandReport
from crawlio.cli.environment import CliEnvironment
from crawlio.domain.identity import ObjectKey
from crawlio.handlers.lambda_runtime import InstalledVersion
from crawlio.handlers.runtime import CrawlioRuntime


class ExplainCommand(Command):
    name: ClassVar[str] = "explain"

    def __init__(self, config: ObjectKey | Path, key: ObjectKey, offline: bool) -> None:
        self._config = config
        self._key = key
        self._offline = offline

    def run(self, environment: CliEnvironment) -> CommandReport:
        runtime = CrawlioRuntime(
            environment.read_config(self._config),
            environment.catalog_ports(self._offline),
            dry_run=True,
            crawlio_version=InstalledVersion().read(),
        )

        return CommandReport(runtime.explainer.explain(self._key).lines())


class ExplainDefinition:
    name = ExplainCommand.name
    summary = "explain what crawlio would decide for one object"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "config",
            type=ConfigLocationArgument(),
            help="config document: a file path or s3://bucket/key",
        )
        parser.add_argument(
            "key",
            type=ObjectUriArgument(),
            help="object to explain: s3://bucket/key",
        )
        parser.add_argument(
            "--offline",
            action="store_true",
            help="skip the Glue catalog and explain from the config alone",
        )

    def command_for(self, arguments: ParsedArguments) -> Command:
        return ExplainCommand(arguments.config, arguments.key, arguments.offline)
