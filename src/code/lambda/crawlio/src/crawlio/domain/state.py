import gzip
import re
import zlib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum

from crawlio.domain.catalog import CorruptSnapshot, frozen_copy
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import Envelope, Provenance
from crawlio.domain.evolution import ResolvedChange
from crawlio.domain.identity import (
    ObjectVersion,
    PartitionRef,
    Sequencer,
    TableRef,
    WriteEvidence,
)
from crawlio.domain.layout import S3Location

REPRODUCIBLE_GZIP_TIMESTAMP = 0
S3_OBJECT_URI_PATTERN = re.compile(r"s3://[^/]+/.+")
LAST_MODIFIED_LABEL = "last_modified"


class StateError(ValueError):
    pass


def _require_aware(label: str, moment: datetime) -> None:
    if moment.utcoffset() is None:
        raise StateError(f"{label} must be timezone aware, got {moment!r}")


def _utc_when_given(label: str, moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    _require_aware(label, moment)
    try:
        return moment.astimezone(UTC)
    except OverflowError as error:
        raise StateError(
            f"{label} cannot be expressed in UTC, got {moment!r}"
        ) from error


def _require_write_ordinal(write_ordinal: object) -> None:
    if type(write_ordinal) is not int or write_ordinal < 0:
        raise StateError(
            f"write_ordinal must be a whole number of at least 0, got {write_ordinal!r}"
        )


def _require_not_blank(label: str, text: str) -> None:
    if not text.strip():
        raise StateError(f"{label} must not be blank, got {text!r}")


def _require_not_blank_when_present(label: str, text: str | None) -> None:
    if text is None:
        return
    _require_not_blank(label, text)


def _require_count(label: str, count: int) -> None:
    if isinstance(count, bool) or count < 0:
        raise StateError(f"{label} must be a whole number of at least 0, got {count!r}")


class ChangeStatus(StrEnum):
    APPLYING = "applying"
    PROPOSED = "proposed"
    QUARANTINED = "quarantined"
    APPLIED = "applied"
    APPROVED = "approved"
    REJECTED = "rejected"
    ROLLED_BACK = "rolled_back"
    SUPERSEDED = "superseded"


def _decompress_snapshot(compressed: bytes) -> str:
    try:
        return gzip.decompress(compressed).decode()
    except (gzip.BadGzipFile, zlib.error, EOFError) as error:
        raise CorruptSnapshot(
            f"compressed snapshot is not complete gzip data ({len(compressed)} bytes)"
        ) from error
    except UnicodeDecodeError as error:
        raise CorruptSnapshot("compressed snapshot does not hold UTF-8 text") from error


@dataclass(frozen=True, slots=True)
class InlineSnapshot:
    compressed: bytes
    snapshot: str = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not self.compressed:
            raise StateError("compressed snapshot must not be empty")
        object.__setattr__(self, "snapshot", _decompress_snapshot(self.compressed))

    @classmethod
    def of(cls, snapshot: str) -> InlineSnapshot:
        compressed = gzip.compress(snapshot.encode(), mtime=REPRODUCIBLE_GZIP_TIMESTAMP)

        return cls(compressed)


@dataclass(frozen=True, slots=True)
class ArchivedSnapshot:
    uri: str

    def __post_init__(self) -> None:
        if S3_OBJECT_URI_PATTERN.fullmatch(self.uri) is None:
            raise StateError(
                f"archived snapshot must be an s3 uri with a bucket and a key, "
                f"got {self.uri!r}"
            )


SnapshotRef = InlineSnapshot | ArchivedSnapshot


@dataclass(frozen=True, slots=True)
class ChangeRecord:
    id: str
    table: TableRef
    status: ChangeStatus
    changes: tuple[ResolvedChange, ...]
    observed_fingerprint: str
    sample_object: ObjectVersion
    previous_snapshot: SnapshotRef | None
    created_at: datetime
    base_version_id: str | None = None
    target_fingerprint: str | None = None
    provenance: Provenance | None = None
    base_change_id: str | None = None
    base_fingerprint: str | None = None

    def __post_init__(self) -> None:
        _require_not_blank("id", self.id)
        _require_not_blank("observed_fingerprint", self.observed_fingerprint)
        _require_aware("created_at", self.created_at)
        _require_not_blank_when_present("base_version_id", self.base_version_id)
        _require_not_blank_when_present("target_fingerprint", self.target_fingerprint)
        _require_not_blank_when_present("base_change_id", self.base_change_id)
        _require_not_blank_when_present("base_fingerprint", self.base_fingerprint)

    def with_status(self, status: ChangeStatus) -> ChangeRecord:
        return replace(self, status=status)


class PartitionStatus(StrEnum):
    REGISTERED = "registered"
    QUARANTINED = "quarantined"
    EMPTY_CANDIDATE = "empty_candidate"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class PartitionState:
    partition: PartitionRef
    status: PartitionStatus
    location: S3Location
    empty_since: datetime | None
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_aware("updated_at", self.updated_at)
        self._require_empty_since_when_empty_candidate()
        self._require_no_empty_since_otherwise()

    def _require_empty_since_when_empty_candidate(self) -> None:
        if not self.is_empty_candidate:
            return
        if self.empty_since is None:
            raise StateError("an empty candidate partition needs empty_since")
        _require_aware("empty_since", self.empty_since)

    def _require_no_empty_since_otherwise(self) -> None:
        if self.is_empty_candidate:
            return
        if self.empty_since is not None:
            raise StateError(
                f"a {self.status.value} partition must not have empty_since, "
                f"got {self.empty_since!r}"
            )

    @classmethod
    def registered(
        cls, partition: PartitionRef, location: S3Location, at: datetime
    ) -> PartitionState:
        return cls(partition, PartitionStatus.REGISTERED, location, None, at)

    @property
    def is_empty_candidate(self) -> bool:
        return self.status is PartitionStatus.EMPTY_CANDIDATE

    def mark_empty_candidate(self, at: datetime) -> PartitionState:
        return replace(
            self,
            status=PartitionStatus.EMPTY_CANDIDATE,
            empty_since=self.empty_since if self.is_empty_candidate else at,
            updated_at=at,
        )

    def mark_registered(self, at: datetime) -> PartitionState:
        return replace(
            self, status=PartitionStatus.REGISTERED, empty_since=None, updated_at=at
        )

    def mark_removed(self, at: datetime) -> PartitionState:
        return replace(
            self, status=PartitionStatus.REMOVED, empty_since=None, updated_at=at
        )


class ReceiptStatus(StrEnum):
    PROCESSING = "processing"
    PUBLISHING = "publishing"
    COMMITTED = "committed"
    QUARANTINED = "quarantined"
    REJECTED = "rejected"
    IGNORED = "ignored"
    SUPERSEDED = "superseded"
    REMOVED = "removed"

    @property
    def is_final(self) -> bool:
        return self in (
            ReceiptStatus.COMMITTED,
            ReceiptStatus.QUARANTINED,
            ReceiptStatus.REJECTED,
            ReceiptStatus.IGNORED,
            ReceiptStatus.SUPERSEDED,
            ReceiptStatus.REMOVED,
        )


class ClaimStatus(StrEnum):
    ACQUIRED = "acquired"
    BUSY = "busy"
    FINALIZED = "finalized"


@dataclass(frozen=True, slots=True)
class Claim:
    version: ObjectVersion
    status: ClaimStatus
    token: str | None = None
    pending: tuple[Envelope, ...] = ()
    intended_receipt: Receipt | None = None
    write_ordinal: int = 0
    final_receipt: Receipt | None = None

    def __post_init__(self) -> None:
        self._require_whole_write_ordinal()
        self._require_token_when_acquired()
        self._require_no_token_otherwise()
        self._require_nothing_pending_otherwise()
        self._require_no_intended_receipt_otherwise()
        self._require_intended_receipt_of_claimed_version()
        self._require_no_write_ordinal_otherwise()
        self._require_no_final_receipt_unless_finalized()
        self._require_final_receipt_of_claimed_version()

    def _require_token_when_acquired(self) -> None:
        if not self.is_acquired:
            return
        if self.token is None:
            raise StateError("an acquired claim needs a token")
        _require_not_blank("token", self.token)

    def _require_no_token_otherwise(self) -> None:
        if self.is_acquired:
            return
        if self.token is not None:
            raise StateError(f"a {self.status.value} claim must not have a token")

    def _require_nothing_pending_otherwise(self) -> None:
        if self.is_acquired:
            return
        if self.has_pending:
            raise StateError(f"a {self.status.value} claim must have nothing pending")

    def _require_no_intended_receipt_otherwise(self) -> None:
        if self.is_acquired:
            return
        if self.intended_receipt is not None:
            raise StateError(
                f"a {self.status.value} claim must have no intended receipt"
            )

    def _require_intended_receipt_of_claimed_version(self) -> None:
        if self.intended_receipt is None:
            return
        if self.intended_receipt.version != self.version:
            raise StateError(
                f"an intended receipt of {self.intended_receipt.version.identity} "
                f"cannot belong to a claim on {self.version.identity}"
            )

    def _require_whole_write_ordinal(self) -> None:
        _require_write_ordinal(self.write_ordinal)

    def _require_no_write_ordinal_otherwise(self) -> None:
        if self.is_acquired:
            return
        if self.write_ordinal != 0:
            raise StateError(
                f"a {self.status.value} claim must have write ordinal 0, "
                f"got {self.write_ordinal!r}"
            )

    def _require_no_final_receipt_unless_finalized(self) -> None:
        if self.status is ClaimStatus.FINALIZED:
            return
        if self.final_receipt is not None:
            raise StateError(f"a {self.status.value} claim must have no final receipt")

    def _require_final_receipt_of_claimed_version(self) -> None:
        if self.final_receipt is None:
            return
        if self.final_receipt.version != self.version:
            raise StateError(
                f"a final receipt of {self.final_receipt.version.identity} "
                f"cannot belong to a claim on {self.version.identity}"
            )

    @classmethod
    def acquired(
        cls,
        version: ObjectVersion,
        token: str,
        pending: tuple[Envelope, ...] = (),
        intended_receipt: Receipt | None = None,
        write_ordinal: int = 0,
    ) -> Claim:
        return cls(
            version,
            ClaimStatus.ACQUIRED,
            token,
            pending,
            intended_receipt,
            write_ordinal,
        )

    @classmethod
    def busy(cls, version: ObjectVersion) -> Claim:
        return cls(version, ClaimStatus.BUSY)

    @classmethod
    def finalized(
        cls, version: ObjectVersion, final_receipt: Receipt | None = None
    ) -> Claim:
        return cls(version, ClaimStatus.FINALIZED, final_receipt=final_receipt)

    @property
    def is_acquired(self) -> bool:
        return self.status is ClaimStatus.ACQUIRED

    @property
    def has_pending(self) -> bool:
        return bool(self.pending)


@dataclass(frozen=True, slots=True)
class Receipt:
    version: ObjectVersion
    status: ReceiptStatus
    partition: PartitionRef | None = None
    fingerprint: str | None = None
    record_count: RecordCount | None = None
    table: TableRef | None = None
    completed_at: datetime | None = None
    sequencer: Sequencer | None = None
    last_modified: datetime | None = None
    write_ordinal: int = 0

    def __post_init__(self) -> None:
        self._normalise_last_modified()
        self._require_whole_write_ordinal()
        self._require_final_status()
        self._require_partition_of_table()
        self._require_aware_completion()

    def _normalise_last_modified(self) -> None:
        object.__setattr__(
            self,
            "last_modified",
            _utc_when_given(LAST_MODIFIED_LABEL, self.last_modified),
        )

    def _require_whole_write_ordinal(self) -> None:
        _require_write_ordinal(self.write_ordinal)

    def _require_final_status(self) -> None:
        if not self.status.is_final:
            raise StateError(
                f"a receipt records a final status, got {self.status.value!r}"
            )

    def _require_partition_of_table(self) -> None:
        if self.partition is None or self.table is None:
            return
        if self.partition.table != self.table:
            raise StateError(
                f"a receipt of table {self.table.qualified_name} cannot hold a "
                f"partition of table {self.partition.table.qualified_name}"
            )

    def _require_aware_completion(self) -> None:
        if self.completed_at is None:
            return
        _require_aware("completed_at", self.completed_at)

    @property
    def evidence(self) -> WriteEvidence | None:
        if self.sequencer is None and self.last_modified is None:
            return None

        return WriteEvidence(self.sequencer, self.last_modified)

    def is_rewritten_by(self, evidence: WriteEvidence) -> bool:
        if not self.version.generation_can_repeat:
            return False
        if self.evidence is None:
            return False

        return evidence.describes_a_newer_write_than(self.evidence)


def _generation_of(item: Receipt | ObjectVersion) -> str:
    if isinstance(item, Receipt):
        return item.version.generation

    return item.generation


def _in_generation_order[Item: (Receipt, ObjectVersion)](
    items: Iterable[Item],
) -> tuple[Item, ...]:
    return tuple(sorted(items, key=_generation_of))


@dataclass(frozen=True, slots=True)
class ObjectReceipts:
    final: tuple[Receipt, ...] = ()
    in_flight: tuple[ObjectVersion, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "final", _in_generation_order(self.final))
        object.__setattr__(self, "in_flight", _in_generation_order(self.in_flight))
        self._require_one_object_key()
        self._require_each_generation_once()

    @property
    def _versions(self) -> tuple[ObjectVersion, ...]:
        return tuple(receipt.version for receipt in self.final) + self.in_flight

    def _require_one_object_key(self) -> None:
        keys = {version.key for version in self._versions}
        if len(keys) > 1:
            raise StateError(
                "receipts of one object cannot span several object keys, "
                f"got {sorted(key.uri for key in keys)}"
            )

    def _require_each_generation_once(self) -> None:
        occurrences = Counter(version.generation for version in self._versions)
        repeated = sorted(
            generation for generation, count in occurrences.items() if count > 1
        )
        if repeated:
            raise StateError(
                "a generation can appear only once among the receipts of an "
                f"object, got {repeated} more than once"
            )


class RunKind(StrEnum):
    RECONCILE = "reconcile"


@dataclass(frozen=True, slots=True)
class RunSummary:
    scope: str
    applied: bool
    status: str
    succeeded: int
    failed: int
    outcomes: Mapping[str, int] = field(default_factory=dict, hash=False)
    error: str | None = None
    cause: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcomes", frozen_copy(self.outcomes))
        _require_not_blank("scope", self.scope)
        _require_not_blank("status", self.status)
        _require_count("succeeded", self.succeeded)
        _require_count("failed", self.failed)
        self._require_valid_outcomes()
        _require_not_blank_when_present("error", self.error)
        _require_not_blank_when_present("cause", self.cause)

    def _require_valid_outcomes(self) -> None:
        for name, count in self.outcomes.items():
            _require_not_blank("outcome name", name)
            _require_count(f"outcome {name!r}", count)


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    kind: RunKind
    table: TableRef
    started_at: datetime
    finished_at: datetime
    summary: RunSummary

    def __post_init__(self) -> None:
        _require_not_blank("run_id", self.run_id)
        _require_aware("started_at", self.started_at)
        _require_aware("finished_at", self.finished_at)
        self._require_not_finished_before_start()

    def _require_not_finished_before_start(self) -> None:
        started_instant = self.started_at.astimezone(UTC)
        finished_instant = self.finished_at.astimezone(UTC)
        if finished_instant < started_instant:
            raise StateError(
                f"a run cannot finish at {self.finished_at!r} "
                f"before it started at {self.started_at!r}"
            )
