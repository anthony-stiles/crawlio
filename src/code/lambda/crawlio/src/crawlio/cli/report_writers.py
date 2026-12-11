import json
from typing import Protocol, TextIO

from crawlio.cli.command import CommandReport, Refusal

CLI_SCHEMA_VERSION = 1


class ReportWriter(Protocol):
    def report(self, command_name: str, report: CommandReport) -> None: ...

    def refusal(self, command_name: str, refusal: Refusal) -> None: ...


class TextReportWriter:
    def __init__(self, stdout: TextIO, stderr: TextIO) -> None:
        self._stdout = stdout
        self._stderr = stderr

    def report(self, command_name: str, report: CommandReport) -> None:
        self._write_lines(self._stdout, report.lines)

    def refusal(self, command_name: str, refusal: Refusal) -> None:
        self._write_lines(self._stdout, refusal.report_lines)
        self._write_lines(self._stderr, refusal.text_lines)

    def _write_lines(self, stream: TextIO, lines: tuple[str, ...]) -> None:
        stream.writelines(f"{line}\n" for line in lines)


class JsonReportWriter:
    def __init__(self, stdout: TextIO) -> None:
        self._stdout = stdout

    def report(self, command_name: str, report: CommandReport) -> None:
        self._write(
            {
                "schemaVersion": CLI_SCHEMA_VERSION,
                "command": command_name,
                "ok": not report.has_violation,
                "applied": report.applied,
                "lines": list(report.lines),
                **report.details,
            }
        )

    def refusal(self, command_name: str, refusal: Refusal) -> None:
        self._write(
            {
                "schemaVersion": CLI_SCHEMA_VERSION,
                "command": command_name,
                "ok": False,
                "error": {"type": refusal.error_type, "message": refusal.message},
                **refusal.details,
            }
        )

    def _write(self, document: dict[str, object]) -> None:
        self._stdout.write(f"{json.dumps(document)}\n")
