import argparse
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TextIO, TypedDict

from crawlio.cli.arguments import (
    CommandDefinition,
    CommandGroup,
    CommandNode,
    ParsedArguments,
)
from crawlio.cli.exit_code import ExitCode
from crawlio.handlers.settings import LogLevel

PROGRAM_NAME = "crawlio"
DEFAULT_LOG_LEVEL = LogLevel.WARNING

type SubCommands = argparse._SubParsersAction[argparse.ArgumentParser]


class ParserOptions(TypedDict):
    allow_abbrev: bool
    color: bool


PARSER_OPTIONS = ParserOptions(allow_abbrev=False, color=False)


@dataclass(frozen=True, slots=True)
class UsageExit:
    code: int


class CommandParser:
    def __init__(self, nodes: Sequence[CommandNode]) -> None:
        self._parser = argparse.ArgumentParser(prog=PROGRAM_NAME, **PARSER_OPTIONS)
        self._common = self._common_options()
        self._add_nodes(
            self._parser.add_subparsers(required=True, metavar="command"), nodes
        )

    def parse(
        self, argv: Sequence[str], stdout: TextIO, stderr: TextIO
    ) -> ParsedArguments | UsageExit:
        try:
            with (
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                return self._parser.parse_args(argv, namespace=ParsedArguments())
        except SystemExit as stop:
            return UsageExit(
                stop.code if isinstance(stop.code, int) else ExitCode.USAGE
            )

    def _add_nodes(self, commands: SubCommands, nodes: Sequence[CommandNode]) -> None:
        for node in nodes:
            if isinstance(node, CommandGroup):
                self._add_group(commands, node)
            else:
                self._add_command(commands, node)

    def _add_group(self, commands: SubCommands, group: CommandGroup) -> None:
        parser = commands.add_parser(group.name, help=group.summary, **PARSER_OPTIONS)
        self._add_nodes(parser.add_subparsers(required=True), group.members)

    def _add_command(
        self, commands: SubCommands, definition: CommandDefinition
    ) -> None:
        parser = commands.add_parser(
            definition.name,
            help=definition.summary,
            parents=[self._common],
            **PARSER_OPTIONS,
        )
        definition.add_arguments(parser)
        parser.set_defaults(definition=definition)

    def _common_options(self) -> argparse.ArgumentParser:
        common = argparse.ArgumentParser(add_help=False, **PARSER_OPTIONS)
        common.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            help="write one JSON object to stdout instead of text",
        )
        common.add_argument(
            "--log-level",
            choices=[level.value for level in LogLevel],
            default=DEFAULT_LOG_LEVEL.value,
            help="minimum level of the JSON log lines on stderr",
        )

        return common
