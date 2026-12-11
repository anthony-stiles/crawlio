import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import chain
from typing import Protocol

from crawlio.cli.argument_types import TableArgument
from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.command import CommandReport
from crawlio.cli.reconciled_table import ReconciledTable
from crawlio.cli.table_request import NamedTable
from crawlio.domain.contract import TableContract
from crawlio.handlers.runtime import CrawlioRuntime


class ContractSelection(Protocol):
    def contracts_in(self, runtime: CrawlioRuntime) -> tuple[TableContract, ...]: ...


class TableSelection(ContractSelection, Protocol):
    def report(
        self, tables: Sequence[ReconciledTable], applied: bool
    ) -> CommandReport: ...


@dataclass(frozen=True, slots=True)
class OneTableSelection:
    table: NamedTable

    def contracts_in(self, runtime: CrawlioRuntime) -> tuple[TableContract, ...]:
        return (self.table.contract_in(runtime),)

    def report(self, tables: Sequence[ReconciledTable], applied: bool) -> CommandReport:
        table = tables[0]
        if table.refusal is not None:
            raise table.refusal.error

        return CommandReport(
            table.lines(),
            applied=applied,
            details={"items": table.item_documents()},
            has_violation=table.needs_attention,
        )


@dataclass(frozen=True, slots=True)
class EveryTableSelection:
    def contracts_in(self, runtime: CrawlioRuntime) -> tuple[TableContract, ...]:
        return runtime.registry.contracts

    def report(self, tables: Sequence[ReconciledTable], applied: bool) -> CommandReport:
        lines = chain.from_iterable(table.headed_lines() for table in tables)
        items = chain.from_iterable(table.item_documents() for table in tables)
        refusals = [
            table.refusal.to_dict() for table in tables if table.refusal is not None
        ]

        return CommandReport(
            tuple(lines),
            applied=applied,
            details={"items": list(items), "refusedTables": refusals},
            has_violation=any(table.needs_attention for table in tables),
        )


class TableSelectionFlags:
    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser, purpose: str) -> None:
        parser.add_argument(
            "--table",
            dest="selected_table",
            type=TableArgument(),
            help=f"table to {purpose}: database.table (default: every table)",
        )

    @staticmethod
    def selection_from(arguments: ParsedArguments) -> TableSelection:
        if arguments.selected_table is None:
            return EveryTableSelection()

        return OneTableSelection(NamedTable(arguments.selected_table))
