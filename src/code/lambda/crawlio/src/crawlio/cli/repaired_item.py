from dataclasses import dataclass
from enum import StrEnum

from crawlio.application.partition_repair import RepairOutcome
from crawlio.cli.item_lines import CountLine, PlanLine
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.ports.errors import TransientError


class RetryOutcome(StrEnum):
    RETRY = "retry"


type ItemOutcome = RepairOutcome | RetryOutcome

OUTCOME_COUNTS = CountLine(RepairOutcome, RetryOutcome)


@dataclass(frozen=True, slots=True)
class RepairedItem:
    item: ReconcileItem
    outcome: ItemOutcome
    error: TransientError | None = None

    @classmethod
    def retried(cls, item: ReconcileItem, error: TransientError) -> RepairedItem:
        return cls(item, RetryOutcome.RETRY, error)

    @property
    def needs_attention(self) -> bool:
        return (
            self.outcome is RetryOutcome.RETRY
            or self.item.action is ReconcileAction.REPORT_VIOLATION
        )

    def line(self) -> str:
        return f"{PlanLine(self.item).text()} -> {self.outcome.value}"

    def to_dict(self) -> dict[str, object]:
        document = {**self.item.to_dict(), "outcome": self.outcome.value}
        if self.error is None:
            return document

        return {
            **document,
            "error": {"type": type(self.error).__name__, "message": str(self.error)},
        }
