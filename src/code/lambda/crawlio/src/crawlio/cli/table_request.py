import argparse
from dataclasses import dataclass
from pathlib import Path

from crawlio.application.partition_repair import PartitionRepair
from crawlio.cli.argument_types import (
    ConfigLocationArgument,
    TableArgument,
    TypedTable,
)
from crawlio.cli.arguments import ParsedArguments
from crawlio.cli.environment import CliEnvironment
from crawlio.cli.resource_flags import ResourceFlags
from crawlio.cli.scope_selection import ScopeSelection
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import ObjectKey
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.handlers.lambda_runtime import InstalledVersion
from crawlio.handlers.runtime import CrawlioRuntime


class TableNotConfiguredError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class PlannedTable:
    repair: PartitionRepair
    items: tuple[ReconcileItem, ...]

    @classmethod
    def of(
        cls,
        runtime: CrawlioRuntime,
        contract: TableContract,
        scope: ScopeSelection,
        apply: bool,
    ) -> PlannedTable:
        items = runtime.planner.plan(contract, scope.scope_for(contract), apply)

        return cls(runtime.repair, tuple(items))

    @property
    def has_violation(self) -> bool:
        return any(
            item.action is ReconcileAction.REPORT_VIOLATION for item in self.items
        )


@dataclass(frozen=True, slots=True)
class NamedTable:
    argument: TypedTable

    def contract_in(self, runtime: CrawlioRuntime) -> TableContract:
        reference = self.argument.ref
        contract = runtime.registry.contract(reference.database, reference.name)
        if contract is None:
            raise TableNotConfiguredError(
                f"table {self.argument.text} is not configured"
            )

        return contract


@dataclass(frozen=True, slots=True)
class RuntimeTarget:
    config: ObjectKey | Path
    resources: ResourceFlags

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "config",
            type=ConfigLocationArgument(),
            help="config document: a file path or s3://bucket/key",
        )
        ResourceFlags.add_arguments(parser)

    @classmethod
    def from_arguments(cls, arguments: ParsedArguments) -> RuntimeTarget:
        return cls(arguments.config, ResourceFlags.from_arguments(arguments))

    def runtime(self, environment: CliEnvironment, apply: bool) -> CrawlioRuntime:
        return CrawlioRuntime(
            environment.read_config(self.config),
            environment.full_ports(self.resources.resolve(environment)),
            dry_run=not apply,
            crawlio_version=InstalledVersion().read(),
        )


@dataclass(frozen=True, slots=True)
class TableTarget:
    runtime_target: RuntimeTarget
    table: TypedTable

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        RuntimeTarget.add_arguments(parser)
        parser.add_argument(
            "--table",
            type=TableArgument(),
            required=True,
            help="table to act on: database.table",
        )

    @classmethod
    def from_arguments(cls, arguments: ParsedArguments) -> TableTarget:
        return cls(RuntimeTarget.from_arguments(arguments), arguments.table)

    def runtime(self, environment: CliEnvironment, apply: bool) -> CrawlioRuntime:
        return self.runtime_target.runtime(environment, apply)


@dataclass(frozen=True, slots=True)
class TableRequest:
    target: TableTarget
    scope: ScopeSelection

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        TableTarget.add_arguments(parser)
        ScopeSelection.add_arguments(parser)

    @classmethod
    def from_arguments(cls, arguments: ParsedArguments) -> TableRequest:
        return cls(
            TableTarget.from_arguments(arguments),
            ScopeSelection.from_arguments(arguments),
        )

    def plan(self, environment: CliEnvironment, apply: bool) -> PlannedTable:
        runtime = self.target.runtime(environment, apply)
        contract = NamedTable(self.target.table).contract_in(runtime)

        return PlannedTable.of(runtime, contract, self.scope, apply)
