from dataclasses import dataclass
from enum import StrEnum

from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import DomainEvent


class CommitDecision(StrEnum):
    UNCHANGED = "unchanged"
    CREATED = "created"
    EVOLVED = "evolved"
    PROPOSED = "proposed"
    QUARANTINED = "quarantined"
    TABLE_MISSING = "table_missing"
    NOT_OWNED = "not_owned"
    CONFLICTED = "conflicted"

    @property
    def registers_data(self) -> bool:
        return self in (
            CommitDecision.UNCHANGED,
            CommitDecision.CREATED,
            CommitDecision.EVOLVED,
            CommitDecision.PROPOSED,
        )


@dataclass(frozen=True, slots=True)
class SchemaCommit:
    decision: CommitDecision
    table: CatalogTable | None
    events: tuple[DomainEvent, ...] = ()
