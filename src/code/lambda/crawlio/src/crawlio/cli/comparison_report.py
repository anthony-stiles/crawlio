from dataclasses import dataclass

from crawlio.application.state_comparison import TableComparison
from crawlio.cli.command import CommandReport


@dataclass(frozen=True, slots=True)
class ComparisonReport:
    comparisons: tuple[TableComparison, ...]

    @property
    def in_sync_count(self) -> int:
        return sum(comparison.in_sync for comparison in self.comparisons)

    @property
    def out_of_sync_count(self) -> int:
        return len(self.comparisons) - self.in_sync_count

    def summary_line(self) -> str:
        return (
            f"{len(self.comparisons)} tables: "
            f"{self.in_sync_count} in sync, {self.out_of_sync_count} out of sync"
        )

    def lines(self) -> tuple[str, ...]:
        table_lines = (line for table in self.comparisons for line in table.lines())

        return (*table_lines, self.summary_line())

    def to_command_report(self) -> CommandReport:
        return CommandReport(
            self.lines(),
            details={"tables": [table.to_dict() for table in self.comparisons]},
            has_violation=self.out_of_sync_count > 0,
        )
