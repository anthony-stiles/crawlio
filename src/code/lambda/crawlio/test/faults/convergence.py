import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema
from crawlio.domain.state import Claim, PartitionStatus, Receipt, ReceiptStatus
from crawlio.ports.receipt_store import ReceiptFenced, ReceiptStore

from ..application.application_fixtures import Lake, table_ref_of

CLASSIFICATION_PARAMETER = "classification"
VARYING_ENVELOPE_FIELDS = frozenset({"correlationId", "occurredAt"})
TIME_BEARING_TYPES = frozenset(
    {EventType.PARTITION_EMPTY_CANDIDATE, EventType.PARTITION_REMOVED}
)
TIME_BEARING_DETAIL = frozenset({"emptySince"})
FINAL_RECEIPT_STATUSES = tuple(status for status in ReceiptStatus if status.is_final)
ID_PREFIX_LENGTH = 10
TIME_BEARING_ID_RULE = (
    "these events embed occurredAt in their id, so the checker requires one id "
    "per table+partition, not the reference id"
)

CATALOG = "catalog"
RECEIPTS = "receipts"
EVENTS = "events"
ANNOUNCEMENTS = "announcements"
CHANGE_RECORDS = "change records"
REMEMBERED_SCHEMAS = "remembered schemas"
INVARIANTS = (
    CATALOG,
    RECEIPTS,
    EVENTS,
    ANNOUNCEMENTS,
    CHANGE_RECORDS,
    REMEMBERED_SCHEMAS,
)

Projection = Callable[[Lake, TableContract], object]
OBJECT_IDENTITY_FIELDS = ("key", "etag", "versionId")


def announced_object_label(item: Mapping[str, object]) -> str:
    return " ".join(f"{name}={item[name]}" for name in OBJECT_IDENTITY_FIELDS)


def announcement_ids_by_object(lake: Lake) -> dict[str, set[str]]:
    announced: defaultdict[str, set[str]] = defaultdict(set)
    for envelope in lake.sink.published:
        if envelope.type is not EventType.PARTITION_AVAILABLE:
            continue
        objects = envelope.detail["objects"]
        assert isinstance(objects, list)
        for item in objects:
            announced[announced_object_label(item)].add(envelope.id)

    return dict(announced)


def assert_one_announcement_per_object(lake: Lake) -> None:
    split = {
        label: sorted(announcement[:ID_PREFIX_LENGTH] for announcement in ids)
        for label, ids in announcement_ids_by_object(lake).items()
        if len(ids) > 1
    }
    assert not split, (
        f"announcements diverged: an object may be published repeatedly but only "
        f"under one PartitionAvailable id, yet {split} were announced under several"
    )


@dataclass(frozen=True, slots=True)
class ConvergenceInputs:
    contracts: tuple[TableContract, ...]
    versions: tuple[ObjectVersion, ...]
    schemas: tuple[Schema, ...]


@dataclass(frozen=True, slots=True)
class EventKey:
    type: EventType
    subject: str


@dataclass(frozen=True, slots=True)
class TableShape:
    schema: Schema
    owner: str | None
    classification: str | None


def table_shape(lake: Lake, contract: TableContract) -> TableShape | None:
    table = lake.table(contract)
    if table is None:
        return None

    return TableShape(
        table.schema, table.owner, table.parameters.get(CLASSIFICATION_PARAMETER)
    )


def partition_locations(
    lake: Lake, contract: TableContract
) -> dict[PartitionValues, S3Location]:
    table = lake.table(contract)
    if table is None:
        return {}

    return {
        partition.values: partition.location
        for partition in lake.catalog.list_partitions(table)
    }


def partition_states(
    lake: Lake, contract: TableContract
) -> dict[PartitionValues, tuple[PartitionStatus, S3Location]]:
    ref = table_ref_of(contract)

    return {
        state.partition.values: (state.status, state.location)
        for status in PartitionStatus
        for state in lake.state.partitions_with_status(ref, status)
    }


def final_receipts(
    lake: Lake, contracts: Iterable[TableContract]
) -> dict[ObjectVersion, Receipt]:
    return {
        receipt.version: replace(receipt, completed_at=None)
        for contract in contracts
        for status in FINAL_RECEIPT_STATUSES
        for receipt in lake.receipts.receipts_for_table(table_ref_of(contract), status)
    }


def remembered_schema_names(
    lake: Lake, contract: TableContract, schemas: Iterable[Schema]
) -> list[tuple[str, ...]]:
    ref = table_ref_of(contract)

    return sorted(
        schema.names
        for schema in schemas
        if lake.state.remembered_schema(ref, schema.fingerprint()) is not None
    )


def change_statuses(lake: Lake, ref: TableRef) -> dict[str, str]:
    return {change.id: change.status.value for change in lake.state.changes(ref)}


def change_ids(lake: Lake, ref: TableRef) -> list[str]:
    return sorted(change.id for change in lake.state.changes(ref))


def event_key(envelope: Envelope) -> EventKey:
    if envelope.type not in TIME_BEARING_TYPES:
        return EventKey(envelope.type, envelope.id)

    partition = json.dumps(envelope.detail["partition"], sort_keys=True)

    return EventKey(envelope.type, f"{envelope.table} {partition}")


def envelope_content(envelope: Envelope) -> dict[str, object]:
    time_bearing = envelope.type in TIME_BEARING_TYPES
    hidden = VARYING_ENVELOPE_FIELDS | ({"id"} if time_bearing else frozenset())
    content = {
        name: value for name, value in envelope.to_dict().items() if name not in hidden
    }
    if time_bearing:
        content["detail"] = {
            name: value
            for name, value in envelope.detail.items()
            if name not in TIME_BEARING_DETAIL
        }

    return content


def envelopes_by_key(lake: Lake) -> dict[EventKey, list[Envelope]]:
    published: defaultdict[EventKey, list[Envelope]] = defaultdict(list)
    for envelope in lake.sink.published:
        published[event_key(envelope)].append(envelope)

    return dict(published)


def envelope_label(envelope: Envelope) -> str:
    return f"{envelope.type.value} {envelope.id[:ID_PREFIX_LENGTH]}"


def require_equal(
    invariant: str, subject: str, expected: object, actual: object
) -> None:
    assert expected == actual, (
        f"{invariant} diverged for {subject}:\n"
        f"  fault-free run: {expected!r}\n"
        f"  crash run:      {actual!r}"
    )


class Convergence:
    def __init__(self, reference: Lake, actual: Lake) -> None:
        self._reference = reference
        self._actual = actual

    def verify(self, inputs: ConvergenceInputs) -> None:
        self.verify_without(inputs)

    def verify_except_receipts(self, inputs: ConvergenceInputs) -> None:
        self.verify_without(inputs, RECEIPTS)

    def verify_only(self, inputs: ConvergenceInputs, *invariants: str) -> None:
        self._require_known(invariants)
        checks = self._checks(inputs)
        for invariant in INVARIANTS:
            if invariant in invariants:
                checks[invariant]()

    def verify_without(self, inputs: ConvergenceInputs, *skipped: str) -> None:
        self._require_known(skipped)
        self.verify_only(inputs, *(name for name in INVARIANTS if name not in skipped))

    def verify_catalog(self, contracts: Iterable[TableContract]) -> None:
        for contract in contracts:
            name = contract.qualified_name
            self._require_same("catalog", f"table {name}", table_shape, contract)
            self._require_same(
                "catalog", f"partitions of {name}", partition_locations, contract
            )
            self._require_same(
                "catalog", f"partition states of {name}", partition_states, contract
            )

    def verify_receipts(self, inputs: ConvergenceInputs) -> None:
        expected = final_receipts(self._reference, inputs.contracts)
        actual = final_receipts(self._actual, inputs.contracts)
        for version in inputs.versions:
            require_equal(
                "receipts",
                f"{version.key.uri} ({version.generation})",
                expected.get(version),
                actual.get(version),
            )

    def verify_events(self) -> None:
        reference = envelopes_by_key(self._reference)
        actual = envelopes_by_key(self._actual)
        self._require_published(reference, actual)
        self._require_nothing_extra(reference, actual)
        for key, published in actual.items():
            self._require_single_id(published)
            self._require_stable_content(reference[key][0], published)

    def verify_change_records(self, contracts: Iterable[TableContract]) -> None:
        for contract in contracts:
            ref = table_ref_of(contract)
            for label, project in (("ids", change_ids), ("statuses", change_statuses)):
                require_equal(
                    "change records",
                    f"{label} of {ref.qualified_name}",
                    project(self._reference, ref),
                    project(self._actual, ref),
                )

    def verify_remembered_schemas(self, inputs: ConvergenceInputs) -> None:
        for contract in inputs.contracts:
            require_equal(
                "remembered schemas",
                f"columns of {contract.qualified_name}",
                remembered_schema_names(self._reference, contract, inputs.schemas),
                remembered_schema_names(self._actual, contract, inputs.schemas),
            )

    def verify_announcements(self) -> None:
        assert_one_announcement_per_object(self._actual)

    def _checks(self, inputs: ConvergenceInputs) -> dict[str, Callable[[], None]]:
        return {
            CATALOG: lambda: self.verify_catalog(inputs.contracts),
            RECEIPTS: lambda: self.verify_receipts(inputs),
            EVENTS: self.verify_events,
            ANNOUNCEMENTS: self.verify_announcements,
            CHANGE_RECORDS: lambda: self.verify_change_records(inputs.contracts),
            REMEMBERED_SCHEMAS: lambda: self.verify_remembered_schemas(inputs),
        }

    @staticmethod
    def _require_known(invariants: Iterable[str]) -> None:
        unknown = sorted(set(invariants) - set(INVARIANTS))
        assert not unknown, f"unknown invariants {unknown}, expected {INVARIANTS}"

    def _require_same(
        self,
        invariant: str,
        subject: str,
        project: Projection,
        contract: TableContract,
    ) -> None:
        require_equal(
            invariant,
            subject,
            project(self._reference, contract),
            project(self._actual, contract),
        )

    @staticmethod
    def _require_published(
        reference: Mapping[EventKey, Sequence[Envelope]],
        actual: Mapping[EventKey, Sequence[Envelope]],
    ) -> None:
        missing = sorted(
            envelope_label(reference[key][0])
            for key in reference.keys() - actual.keys()
        )
        assert not missing, (
            f"events diverged: the fault-free run published {missing} "
            f"but the crash run never did"
        )

    @staticmethod
    def _require_nothing_extra(
        reference: Mapping[EventKey, Sequence[Envelope]],
        actual: Mapping[EventKey, Sequence[Envelope]],
    ) -> None:
        extra = sorted(
            envelope_label(actual[key][0]) for key in actual.keys() - reference.keys()
        )
        assert not extra, (
            f"events diverged: the crash run published {extra} "
            f"that the fault-free run never did"
        )

    @staticmethod
    def _require_single_id(published: Sequence[Envelope]) -> None:
        ids = sorted({envelope.id[:ID_PREFIX_LENGTH] for envelope in published})
        rule = (
            f" ({TIME_BEARING_ID_RULE})"
            if published[0].type in TIME_BEARING_TYPES
            else ""
        )
        assert len(ids) == 1, (
            f"events diverged: {published[0].type.value} for {published[0].table} "
            f"was published under {len(ids)} different ids {ids}{rule}"
        )

    @staticmethod
    def _require_stable_content(
        reference: Envelope, published: Sequence[Envelope]
    ) -> None:
        subject = f"envelope {envelope_label(reference)}"
        for envelope in published:
            require_equal(
                "events",
                subject,
                envelope_content(reference),
                envelope_content(envelope),
            )


def verify_fenced(receipts: ReceiptStore, stale_claims: Sequence[Claim]) -> None:
    for claim in stale_claims:
        _require_stage_fenced(receipts, claim)
        _require_complete_fenced(receipts, claim)


def _require_stage_fenced(receipts: ReceiptStore, claim: Claim) -> None:
    try:
        receipts.stage(claim, ())
    except ReceiptFenced:
        return
    raise AssertionError(
        f"fencing failed: the stale claim on {claim.version.key.uri} could still stage"
    )


def _require_complete_fenced(receipts: ReceiptStore, claim: Claim) -> None:
    try:
        receipts.complete(claim, Receipt(claim.version, ReceiptStatus.IGNORED))
    except ReceiptFenced:
        return
    raise AssertionError(
        f"fencing failed: the stale claim on {claim.version.key.uri} "
        f"could still complete"
    )
