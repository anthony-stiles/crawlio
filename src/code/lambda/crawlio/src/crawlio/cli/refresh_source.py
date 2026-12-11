import argparse
from dataclasses import dataclass

from crawlio.application.schema_refresh import (
    RefreshFrom,
    RefreshLatest,
    RefreshSource,
)
from crawlio.cli.argument_types import ObjectUriArgument
from crawlio.cli.arguments import ParsedArguments
from crawlio.domain.identity import ObjectKey


@dataclass(frozen=True, slots=True)
class RefreshSourceFlags:
    keys: tuple[ObjectKey, ...]
    latest: int | None

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument(
            "--from",
            action="extend",
            dest="from_keys",
            metavar="URI",
            nargs="+",
            type=ObjectUriArgument(),
            help="files to merge into the table: s3://bucket/key",
        )
        group.add_argument(
            "--latest",
            dest="latest_count",
            metavar="COUNT",
            type=int,
            help="merge the files of the newest COUNT receipts of the table",
        )

    @classmethod
    def from_arguments(cls, arguments: ParsedArguments) -> RefreshSourceFlags:
        return cls(tuple(arguments.from_keys or ()), arguments.latest_count)

    def source(self) -> RefreshSource:
        if self.latest is not None:
            return RefreshLatest(self.latest)

        return RefreshFrom(self.keys)
