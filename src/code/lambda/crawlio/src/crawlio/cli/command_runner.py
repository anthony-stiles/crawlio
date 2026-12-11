from crawlio.application.explain import ExplainError
from crawlio.application.partition_repair import RepairError
from crawlio.application.reconcile import ReconcileError
from crawlio.application.rollback import RollbackError
from crawlio.application.schema_refresh import RefreshError
from crawlio.application.versions import VersionPruneError
from crawlio.cli.command import Command
from crawlio.cli.environment import CliEnvironment, CliResourcesError
from crawlio.cli.exit_code import ExitCode
from crawlio.cli.report_writers import ReportWriter
from crawlio.cli.table_request import TableNotConfiguredError
from crawlio.config.errors import ConfigError
from crawlio.handlers.config_source import ConfigSourceError
from crawlio.ports.catalog import NotOwned

REFUSED_ERRORS = (
    ConfigError,
    ConfigSourceError,
    ExplainError,
    CliResourcesError,
    ReconcileError,
    RepairError,
    TableNotConfiguredError,
    VersionPruneError,
    RollbackError,
    RefreshError,
    NotOwned,
)


class CommandRunner:
    def __init__(self, environment: CliEnvironment, writer: ReportWriter) -> None:
        self._environment = environment
        self._writer = writer

    def run(self, command: Command) -> ExitCode:
        try:
            report = command.run(self._environment)
        except REFUSED_ERRORS as error:
            self._writer.refusal(command.name, command.refusal_for(error))

            return ExitCode.REFUSED
        self._writer.report(command.name, report)
        if report.has_violation:
            return ExitCode.REFUSED

        return ExitCode.SUCCESS
