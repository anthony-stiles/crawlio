from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from crawlio.domain.identity import ObjectKey, ObjectVersion


class ObjectEventError(ValueError):
    pass


class ObjectEventKind(StrEnum):
    CREATED = "created"
    REMOVED = "removed"
    LIFECYCLE_EXPIRED = "lifecycle_expired"


@dataclass(frozen=True, slots=True)
class ObjectEvent:
    kind: ObjectEventKind
    key: ObjectKey
    version: ObjectVersion | None
    occurred_at: datetime
    correlation_id: str

    def __post_init__(self) -> None:
        self._require_version_for_created_object()
        self._require_version_of_the_same_object()
        self._require_timezone_aware_timestamp()
        self._require_correlation_id()

    def _require_version_for_created_object(self) -> None:
        if self.kind is ObjectEventKind.CREATED and self.version is None:
            raise ObjectEventError(
                f"a created event for {self.key.uri!r} needs an object version"
            )

    def _require_version_of_the_same_object(self) -> None:
        if self.version is not None and self.version.key != self.key:
            raise ObjectEventError(
                f"version of {self.version.key.uri!r} does not belong to "
                f"{self.key.uri!r}"
            )

    def _require_timezone_aware_timestamp(self) -> None:
        if self.occurred_at.utcoffset() is None:
            raise ObjectEventError(
                f"occurred_at must be timezone aware, got {self.occurred_at!r}"
            )

    def _require_correlation_id(self) -> None:
        if not self.correlation_id.strip():
            raise ObjectEventError(
                f"correlation_id must not be blank, got {self.correlation_id!r}"
            )
