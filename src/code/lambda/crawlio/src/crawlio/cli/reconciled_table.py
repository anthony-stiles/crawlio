from dataclasses import dataclass

from crawlio.cli.repaired_item import OUTCOME_COUNTS, RepairedItem
from crawlio.domain.contract import TableContract


@dataclass(frozen=True, slots=True)
class TableRefusal:
    contract: TableContract
    error: Exception

    def line(self) -> str:
        return f"refused: {type(self.error).__name__}: {self.error}"

    def to_dict(self) -> dict[str, object]:
        return {
            "database": self.contract.database,
            "table": self.contract.name,
            "error": {"type": type(self.error).__name__, "message": str(self.error)},
        }


@dataclass(frozen=True, slots=True)
class ReconciledTable:
    contract: TableContract
    entries: tuple[RepairedItem, ...]
    refusal: TableRefusal | None = None

    @property
    def needs_attention(self) -> bool:
        return self.refusal is not None or any(
            entry.needs_attention for entry in self.entries
        )

    def headed_lines(self) -> tuple[str, ...]:
        return (f"table {self.contract.qualified_name}", *self.lines())

    def lines(self) -> tuple[str, ...]:
        return (
            *(entry.line() for entry in self.entries),
            OUTCOME_COUNTS.text([entry.outcome for entry in self.entries]),
            *self._refusal_lines(),
        )

    def item_documents(self) -> list[dict[str, object]]:
        return [entry.to_dict() for entry in self.entries]

    def _refusal_lines(self) -> tuple[str, ...]:
        if self.refusal is None:
            return ()

        return (self.refusal.line(),)
