import argparse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from crawlio.cli.argument_types import TypedTable
from crawlio.cli.command import Command
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location


class CommandDefinition(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def summary(self) -> str: ...

    def add_arguments(self, parser: argparse.ArgumentParser) -> None: ...

    def command_for(self, arguments: ParsedArguments) -> Command: ...


@dataclass(frozen=True, slots=True)
class CommandGroup:
    name: str
    summary: str
    members: tuple[CommandNode, ...]


type CommandNode = CommandDefinition | CommandGroup


class ParsedArguments(argparse.Namespace):
    definition: CommandDefinition
    as_json: bool
    log_level: str
    config: ObjectKey | Path
    key: ObjectKey
    offline: bool
    table: TypedTable
    selected_table: TypedTable | None
    since: datetime | None
    scope: str | None
    apply: bool
    state_table: str | None
    objects_table: str | None
    archive: str | None
    readmit: bool
    from_keys: list[ObjectKey] | None
    latest_count: int | None
    database: str
    table_name: str
    keep: int
    export: S3Location
    change_id: str
