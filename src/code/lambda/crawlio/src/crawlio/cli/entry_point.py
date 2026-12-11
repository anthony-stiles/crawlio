import os
import sys
from collections.abc import Sequence
from typing import TextIO

from crawlio.adapters.system.json_logging import JsonLogging
from crawlio.cli.arguments import CommandNode
from crawlio.cli.command_parser import CommandParser, UsageExit
from crawlio.cli.command_runner import CommandRunner
from crawlio.cli.environment import AwsCliEnvironment, CliEnvironment
from crawlio.cli.explain_command import ExplainDefinition
from crawlio.cli.plan_command import PlanDefinition
from crawlio.cli.reconcile_command import ReconcileDefinition
from crawlio.cli.report_writers import JsonReportWriter, ReportWriter, TextReportWriter
from crawlio.cli.rollback_command import RollbackDefinition
from crawlio.cli.schema_command import SCHEMA_GROUP
from crawlio.cli.state_command import STATE_GROUP
from crawlio.cli.validate_command import ValidateDefinition
from crawlio.cli.versions_command import VERSIONS_GROUP

COMMAND_DEFINITIONS: tuple[CommandNode, ...] = (
    ValidateDefinition(),
    ExplainDefinition(),
    PlanDefinition(),
    ReconcileDefinition(),
    VERSIONS_GROUP,
    RollbackDefinition(),
    SCHEMA_GROUP,
    STATE_GROUP,
)


def _writer_for(as_json: bool, stdout: TextIO, stderr: TextIO) -> ReportWriter:
    if as_json:
        return JsonReportWriter(stdout)

    return TextReportWriter(stdout, stderr)


def main(
    argv: Sequence[str] | None = None,
    *,
    environment: CliEnvironment | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    arguments = CommandParser(COMMAND_DEFINITIONS).parse(
        sys.argv[1:] if argv is None else argv, out, err
    )
    if isinstance(arguments, UsageExit):
        return arguments.code
    JsonLogging(err).install(arguments.log_level)
    runner = CommandRunner(
        AwsCliEnvironment(os.environ) if environment is None else environment,
        _writer_for(arguments.as_json, out, err),
    )

    return runner.run(arguments.definition.command_for(arguments))
