from collections import Counter
from collections.abc import Sequence
from enum import StrEnum
from itertools import chain

from crawlio.domain.reconcile_plan import ReconcileItem

NO_VALUES = "-"
VALUE_SEPARATOR = "/"
NO_ITEMS = "0 items"


class PlanLine:
    def __init__(self, item: ReconcileItem) -> None:
        self._item = item

    def text(self) -> str:
        values = VALUE_SEPARATOR.join(self._item.values) or NO_VALUES

        return f"{self._item.action.value} {values} {self._item.location.uri}"


class CountLine[LabelT: StrEnum]:
    def __init__(self, *label_sets: type[LabelT]) -> None:
        self._labels = tuple(chain.from_iterable(label_sets))

    def text(self, observed: Sequence[LabelT]) -> str:
        if not observed:
            return NO_ITEMS
        counts = Counter(observed)
        breakdown = ", ".join(
            f"{label.value}={counts[label]}" for label in self._labels if counts[label]
        )

        return f"{len(observed)} items: {breakdown}"
