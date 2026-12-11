import argparse
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from crawlio.application.reconcile import ReconcileScope
from crawlio.cli.argument_types import InstantArgument
from crawlio.cli.arguments import ParsedArguments
from crawlio.domain.contract import TableContract


class ScopeChoice(StrEnum):
    RECENT = "recent"
    ALL = "all"


@dataclass(frozen=True, slots=True)
class ScopeSelection:
    since: datetime | None
    choice: ScopeChoice | None

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        group = parser.add_mutually_exclusive_group()
        group.add_argument(
            "--since",
            type=InstantArgument(),
            help="only partitions changed since this ISO 8601 instant, with a timezone",
        )
        group.add_argument(
            "--scope",
            choices=[choice.value for choice in ScopeChoice],
            help=(
                f"{ScopeChoice.RECENT.value}: the lookback of each table (default), "
                f"{ScopeChoice.ALL.value}: every partition"
            ),
        )

    @classmethod
    def from_arguments(cls, arguments: ParsedArguments) -> ScopeSelection:
        if arguments.scope is None:
            return cls(arguments.since, None)

        return cls(arguments.since, ScopeChoice(arguments.scope))

    def scope_for(self, contract: TableContract) -> ReconcileScope:
        if self.choice is ScopeChoice.ALL:
            return ReconcileScope.all()
        if self.since is not None:
            return ReconcileScope.since(self.since)

        return ReconcileScope.recent(contract.reconcile_lookback)
