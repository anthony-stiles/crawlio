import gzip
import hashlib
import json
import uuid
import zlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import islice
from typing import TYPE_CHECKING, NoReturn

from boto3.dynamodb.conditions import Attr, ConditionBase, Key
from boto3.dynamodb.types import TypeDeserializer

from crawlio.adapters.aws.dynamo_expressions import RequestExpressions
from crawlio.adapters.aws.dynamo_item_reader import (
    ItemReader,
    decode_item,
    decode_object_version,
    encode_object,
    item_error,
)
from crawlio.adapters.aws.dynamo_items import (
    EPOCH,
    epoch_seconds,
    paged_items,
    stored_bytes,
    timestamp_text,
)
from crawlio.domain.counts import RecordCount, RecordCountQuality
from crawlio.domain.events import Envelope, EventError
from crawlio.domain.identity import (
    PARTITION_PATH_SEPARATOR,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    PartitionRef,
    Sequencer,
    TableRef,
    WriteEvidence,
)
from crawlio.domain.retention import RECEIPT_TTL
from crawlio.domain.state import (
    REPRODUCIBLE_GZIP_TIMESTAMP,
    Claim,
    ObjectReceipts,
    Receipt,
    ReceiptStatus,
)
from crawlio.ports.clock import Clock
from crawlio.ports.errors import TransientError
from crawlio.ports.receipt_store import ReceiptFenced, StagedEnvelopesTooLarge

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_dynamodb.type_defs import (
        GetItemInputTableGetItemTypeDef,
        QueryInputTableQueryTypeDef,
        TableAttributeValueTypeDef,
        UpdateItemInputTableUpdateItemTypeDef,
    )

ONE_MILLISECOND = timedelta(milliseconds=1)
ONE_SECOND = timedelta(seconds=1)
DEFAULT_TTL = RECEIPT_TTL
STAGING_LIMIT_BYTES = 350 * 1024
OBJECT_KEY_PREFIX = "OBJ#"
TABLE_INDEX_PREFIX = "TABLE#"
RECEIPT_INDEX = "gsi1"
PENDING_ENVELOPES = "pendingEnvelopes"
CLAIMED_OBJECT = "claimedObject"
PARTITION_TABLE = "partitionTable"
INTENDED_RECEIPT = "intendedReceipt"
EXPIRY = "expiresAt"
REOPENED_INDEX_LABEL = "reopened"
REOPENED_REMOVALS = (
    "token",
    "leaseUntil",
    EXPIRY,
    PENDING_ENVELOPES,
    INTENDED_RECEIPT,
    "updatedAt",
    "partition",
    "partitionKeys",
    PARTITION_TABLE,
    "fingerprint",
    "recordCount",
    "recordCountQuality",
)
IN_FLIGHT_STATUSES = [ReceiptStatus.PROCESSING.value, ReceiptStatus.PUBLISHING.value]
FINAL_STATUSES = frozenset(status.value for status in ReceiptStatus if status.is_final)
WRITE_SEQUENCER = "writeSequencer"
WRITE_LAST_MODIFIED = "writeLastModified"
WRITE_ORDINAL = "writeOrdinal"
MARK_ATTRIBUTES = (WRITE_SEQUENCER, WRITE_LAST_MODIFIED)
GENERATION_ATTRIBUTES = ("status", *MARK_ATTRIBUTES, WRITE_ORDINAL, CLAIMED_OBJECT)
COMPLETED_AT = "completedAt"
REWRITE_ATTEMPTS = 3
REWRITTEN_REMOVALS = (*REOPENED_REMOVALS, "table", "gsi1pk", "gsi1sk")
UPDATE_ITEM_OPERATION = "dynamodb.UpdateItem"
CONDITION_FAILED_CODE = "ConditionalCheckFailedException"


@dataclass(frozen=True, slots=True)
class _Quarantine:
    table: TableRef | None


@dataclass(frozen=True, slots=True)
class _WriteMark:
    sequencer: Sequencer | None = None
    last_modified: datetime | None = None

    @property
    def evidence(self) -> WriteEvidence | None:
        if self.sequencer is None and self.last_modified is None:
            return None

        return WriteEvidence(self.sequencer, self.last_modified)

    def raised_by(self, seen: WriteEvidence | None) -> _WriteMark:
        held = self.evidence
        if seen is None:
            return self
        raised = seen if held is None else held.merged_with(seen)

        return _WriteMark(raised.sequencer, raised.last_modified)

    def unchanged(self) -> ConditionBase:
        return _equals_or_absent(
            WRITE_SEQUENCER, _optional_sequencer_text(self.sequencer)
        ) & _equals_or_absent(
            WRITE_LAST_MODIFIED, _optional_epoch_seconds(self.last_modified)
        )

    def record_in(self, update: _UpdateExpression) -> None:
        update.assign_or_remove(
            WRITE_SEQUENCER, _optional_sequencer_text(self.sequencer)
        )
        update.assign_or_remove(
            WRITE_LAST_MODIFIED, _optional_epoch_seconds(self.last_modified)
        )


@dataclass(frozen=True, slots=True)
class _StoredGeneration:
    status: ReceiptStatus
    mark: _WriteMark
    ordinal: int | None

    def is_rewritten_by(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        if not self.status.is_final:
            return False
        receipt = Receipt(
            version,
            self.status,
            sequencer=self.mark.sequencer,
            last_modified=self.mark.last_modified,
        )

        return receipt.is_rewritten_by(evidence)

    def unchanged(self) -> ConditionBase:
        return (
            Attr("status").eq(self.status.value)
            & self.mark.unchanged()
            & _equals_or_absent(WRITE_ORDINAL, self.ordinal)
        )


def _epoch_milliseconds(moment: datetime) -> int:
    return (moment - EPOCH) // ONE_MILLISECOND


def _expiry_seconds(moment: datetime) -> int:
    return (moment - EPOCH) // ONE_SECOND


def _optional_epoch_seconds(moment: datetime | None) -> Decimal | None:
    return None if moment is None else epoch_seconds(moment)


def _optional_sequencer_text(sequencer: Sequencer | None) -> str | None:
    return None if sequencer is None else sequencer.value


def _object_partition(key: ObjectKey) -> str:
    object_hash = hashlib.sha256(f"{key.bucket}/{key.key}".encode()).hexdigest()

    return f"{OBJECT_KEY_PREFIX}{object_hash}"


def _item_key(version: ObjectVersion) -> dict[str, str]:
    return {"pk": _object_partition(version.key), "sk": version.generation}


def _receipt_sort_key(completed_at: str, version: ObjectVersion) -> str:
    key_hash = hashlib.sha256(version.key.key.encode()).hexdigest()

    return f"{completed_at}#{key_hash}"


def _index_partition(table: TableRef, label: str) -> str:
    return f"{TABLE_INDEX_PREFIX}{table.qualified_name}#{label}"


def _require_positive_limit(limit: int | None) -> None:
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be at least 1, got {limit}")


def _token_of(claim: Claim) -> str:
    if claim.token is None:
        raise ReceiptFenced(claim.version)

    return claim.token


def _require_claimed_version(claim: Claim, receipt: Receipt) -> None:
    if receipt.version != claim.version:
        raise ReceiptFenced(claim.version)


def _claimable_at(now: datetime) -> ConditionBase:
    in_flight = Attr("status").is_in(IN_FLIGHT_STATUSES)
    lease_over = Attr("leaseUntil").not_exists() | Attr("leaseUntil").lt(
        _epoch_milliseconds(now)
    )

    return Attr("pk").not_exists() | (in_flight & lease_over)


def _held_by(token: str) -> ConditionBase:
    return Attr("token").eq(token)


def _is_blank(evidence: WriteEvidence) -> bool:
    return evidence.sequencer is None and evidence.last_modified is None


def _equals_or_absent(
    attribute: str, value: str | int | Decimal | None
) -> ConditionBase:
    if value is None:
        return Attr(attribute).not_exists()

    return Attr(attribute).eq(value)


def _quarantined_in(table: TableRef | None) -> ConditionBase:
    quarantined = Attr("status").eq(ReceiptStatus.QUARANTINED.value)
    if table is None:
        return quarantined & Attr("table").not_exists()

    return quarantined & Attr("table").eq(table.qualified_name)


def _compress_envelopes(envelopes: Sequence[Envelope]) -> bytes:
    payload = json.dumps(
        [envelope.to_dict() for envelope in envelopes], separators=(",", ":")
    )

    return gzip.compress(payload.encode(), mtime=REPRODUCIBLE_GZIP_TIMESTAMP)


def _parsed_entries(compressed: bytes) -> object:
    try:
        return json.loads(gzip.decompress(compressed))
    except (OSError, EOFError, zlib.error, ValueError) as error:
        raise EventError(f"staged envelopes are unreadable: {error}") from error


def _envelope_from(entry: object) -> Envelope:
    if not isinstance(entry, Mapping):
        raise EventError(f"a staged envelope must be an object, got {entry!r}")

    return Envelope.from_dict(entry)


def _envelopes_in(compressed: bytes) -> tuple[Envelope, ...]:
    entries = _parsed_entries(compressed)
    if not isinstance(entries, list):
        raise EventError(f"staged envelopes must be an array, got {entries!r}")

    return tuple(_envelope_from(entry) for entry in entries)


def _decode_pending(attributes: Mapping[str, object]) -> tuple[Envelope, ...]:
    if PENDING_ENVELOPES not in attributes:
        return ()
    compressed = stored_bytes(attributes[PENDING_ENVELOPES])
    if compressed is None:
        raise EventError("staged envelopes are not stored as binary")

    return _envelopes_in(compressed)


def _decode_partition(reader: ItemReader) -> PartitionRef | None:
    path = reader.optional_text("partition")
    if path is None:
        return None
    table = TableRef.parse(reader.text(PARTITION_TABLE))
    values = tuple(path.split(PARTITION_PATH_SEPARATOR))

    return PartitionRef(table, reader.texts("partitionKeys"), values)


def _decode_record_count(reader: ItemReader) -> RecordCount | None:
    quality = reader.optional_text("recordCountQuality")
    value = reader.optional_integer("recordCount")
    if quality is None:
        if value is not None:
            raise ValueError("attribute 'recordCount' is stored without a quality")

        return None

    return RecordCount(value, RecordCountQuality(quality))


def _decode_write_sequencer(reader: ItemReader) -> Sequencer | None:
    text = reader.optional_text(WRITE_SEQUENCER)

    return None if text is None else Sequencer(text)


def _decode_stored_ordinal(reader: ItemReader) -> int | None:
    ordinal = reader.optional_integer(WRITE_ORDINAL)
    if ordinal is not None and ordinal < 0:
        raise ValueError(f"attribute {WRITE_ORDINAL!r} is negative")

    return ordinal


def _decode_write_ordinal(reader: ItemReader) -> int:
    return _decode_stored_ordinal(reader) or 0


def _decode_write_mark(reader: ItemReader) -> _WriteMark:
    return _WriteMark(
        _decode_write_sequencer(reader),
        reader.optional_epoch_moment(WRITE_LAST_MODIFIED),
    )


def _decode_stored_generation(reader: ItemReader) -> _StoredGeneration:
    status = ReceiptStatus(reader.text("status"))
    mark = _decode_write_mark(reader)
    ordinal = _decode_stored_ordinal(reader)
    if status.is_final:
        _require_claimed_object(reader)

    return _StoredGeneration(status, mark, ordinal)


def _require_claimed_object(reader: ItemReader) -> None:
    reader.entry(CLAIMED_OBJECT)


def _decode_receipt(
    version: ObjectVersion,
    table: TableRef | None,
    completed_at: datetime | None,
    reader: ItemReader,
) -> Receipt:
    return Receipt(
        version,
        ReceiptStatus(reader.text("status")),
        _decode_partition(reader),
        reader.optional_text("fingerprint"),
        _decode_record_count(reader),
        table,
        completed_at,
        _decode_write_sequencer(reader),
        reader.optional_epoch_moment(WRITE_LAST_MODIFIED),
        _decode_write_ordinal(reader),
    )


def _decode_stored_receipt(table: TableRef | None, reader: ItemReader) -> Receipt:
    return _decode_receipt(
        decode_object_version(reader), table, reader.moment("updatedAt"), reader
    )


def _receipt_in(table: TableRef, item: Mapping[str, object]) -> Receipt:
    return decode_item(item, lambda reader: _decode_stored_receipt(table, reader))


def _stored_table(reader: ItemReader) -> TableRef | None:
    text = reader.optional_text("table")

    return None if text is None else TableRef.parse(text)


def _decode_intended_receipt(reader: ItemReader) -> Receipt | None:
    intended = reader.optional_entry(INTENDED_RECEIPT)
    if intended is None:
        return None

    return _decode_receipt(
        decode_object_version(intended.entry("object")),
        _stored_table(intended),
        intended.optional_moment(COMPLETED_AT),
        intended,
    )


def _require_stored_under(item: Mapping[str, object], version: ObjectVersion) -> None:
    if (item.get("pk"), item.get("sk")) != tuple(_item_key(version).values()):
        raise ValueError("the item keys do not belong to the version it stores")


def _decode_final_receipt(item: Mapping[str, object], reader: ItemReader) -> Receipt:
    receipt = _decode_stored_receipt(_stored_table(reader), reader)
    _require_stored_under(item, receipt.version)

    return receipt


def _decode_claimed_version(
    item: Mapping[str, object], reader: ItemReader
) -> ObjectVersion:
    version = decode_object_version(reader.entry(CLAIMED_OBJECT))
    _require_stored_under(item, version)

    return version


def _decode_generation(
    item: Mapping[str, object], reader: ItemReader
) -> Receipt | ObjectVersion:
    if ReceiptStatus(reader.text("status")).is_final:
        return _decode_final_receipt(item, reader)

    return _decode_claimed_version(item, reader)


def _generation_in(item: Mapping[str, object]) -> Receipt | ObjectVersion:
    return decode_item(item, lambda reader: _decode_generation(item, reader))


def _final_receipt_in(item: Mapping[str, object]) -> Receipt:
    return decode_item(item, lambda reader: _decode_final_receipt(item, reader))


def _claimed_version_in(item: Mapping[str, object]) -> ObjectVersion:
    return decode_item(item, lambda reader: _decode_claimed_version(item, reader))


def _listing_order(version: ObjectVersion) -> tuple[str, str]:
    return (version.key.uri, version.generation)


def _listing_request(
    table: TableRef, label: str, limit: int | None
) -> QueryInputTableQueryTypeDef:
    expressions = RequestExpressions()
    condition = expressions.key_condition(
        Key("gsi1pk").eq(_index_partition(table, label))
    )
    request: QueryInputTableQueryTypeDef = {
        "IndexName": RECEIPT_INDEX,
        "KeyConditionExpression": condition,
        "ExpressionAttributeNames": expressions.names,
        "ExpressionAttributeValues": expressions.values,
        "ScanIndexForward": False,
    }
    if limit is not None:
        request["Limit"] = limit

    return request


def _object_request(key: ObjectKey) -> QueryInputTableQueryTypeDef:
    expressions = RequestExpressions()
    condition = expressions.key_condition(Key("pk").eq(_object_partition(key)))

    return {
        "KeyConditionExpression": condition,
        "ExpressionAttributeNames": expressions.names,
        "ExpressionAttributeValues": expressions.values,
        "ConsistentRead": True,
    }


class _UpdateExpression:
    def __init__(self) -> None:
        self._assignments: list[str] = []
        self._removals: list[str] = []
        self._additions: list[str] = []
        self.names: dict[str, str] = {}
        self.values: dict[str, TableAttributeValueTypeDef] = {}

    @property
    def text(self) -> str:
        clauses = []
        if self._assignments:
            clauses.append(f"SET {', '.join(self._assignments)}")
        if self._removals:
            clauses.append(f"REMOVE {', '.join(self._removals)}")
        if self._additions:
            clauses.append(f"ADD {', '.join(self._additions)}")

        return " ".join(clauses)

    def assign(self, attribute: str, value: TableAttributeValueTypeDef) -> None:
        self._assignments.append(f"#{attribute} = :{attribute}")
        self._bind_name(attribute)
        self.values[f":{attribute}"] = value

    def assign_unless_present(
        self, attribute: str, value: TableAttributeValueTypeDef
    ) -> None:
        self._assignments.append(
            f"#{attribute} = if_not_exists(#{attribute}, :{attribute})"
        )
        self._bind_name(attribute)
        self.values[f":{attribute}"] = value

    def assign_or_remove(
        self, attribute: str, value: TableAttributeValueTypeDef | None
    ) -> None:
        if value is None:
            self.remove(attribute)
        else:
            self.assign(attribute, value)

    def assign_member_or_remove(
        self, attribute: str, member: str, value: TableAttributeValueTypeDef | None
    ) -> None:
        path = f"#{attribute}.#{member}"
        self._bind_name(attribute)
        self._bind_name(member)
        if value is None:
            self._removals.append(path)
        else:
            self._assignments.append(f"{path} = :{attribute}_{member}")
            self.values[f":{attribute}_{member}"] = value

    def remove(self, *attributes: str) -> None:
        for attribute in attributes:
            self._removals.append(f"#{attribute}")
            self._bind_name(attribute)

    def increase(self, attribute: str, amount: int) -> None:
        self._additions.append(f"#{attribute} :{attribute}")
        self._bind_name(attribute)
        self.values[f":{attribute}"] = amount

    def _bind_name(self, attribute: str) -> None:
        self.names[f"#{attribute}"] = attribute


def _acquisition(
    version: ObjectVersion, token: str, lease_until: datetime
) -> _UpdateExpression:
    update = _UpdateExpression()
    update.assign_unless_present("status", ReceiptStatus.PROCESSING.value)
    update.assign("token", token)
    update.assign("leaseUntil", _epoch_milliseconds(lease_until))
    update.assign("bucket", version.key.bucket)
    update.assign("key", version.key.key)
    _assign_object_metadata(update, version)
    update.assign(CLAIMED_OBJECT, encode_object(version))
    update.remove(EXPIRY)

    return update


def _assign_object_metadata(update: _UpdateExpression, version: ObjectVersion) -> None:
    update.assign("size", version.size)
    update.assign("etag", version.etag)
    update.assign_or_remove("sequencer", version.sequencer)
    update.assign_or_remove("versionId", version.version_id)
    update.assign_or_remove(
        "lastModified", _optional_epoch_seconds(version.last_modified)
    )
    _assign_checksum(update, version.checksum)


def _assign_checksum(
    update: _UpdateExpression, checksum: ObjectChecksum | None
) -> None:
    if checksum is None:
        update.remove("checksumSha256", "checksumType")
    else:
        update.assign("checksumSha256", checksum.sha256)
        update.assign("checksumType", checksum.checksum_type.value)


def _assign_index(
    update: _UpdateExpression, receipt: Receipt, table: TableRef, completed_at: str
) -> None:
    update.assign("gsi1pk", _index_partition(table, receipt.status.value))
    update.assign("gsi1sk", _receipt_sort_key(completed_at, receipt.version))


def _outcome_attributes(receipt: Receipt) -> dict[str, TableAttributeValueTypeDef]:
    attributes: dict[str, TableAttributeValueTypeDef] = {}
    if receipt.table is not None:
        attributes["table"] = receipt.table.qualified_name
    if receipt.partition is not None:
        attributes["partition"] = receipt.partition.path
        attributes["partitionKeys"] = list(receipt.partition.keys)
        attributes[PARTITION_TABLE] = receipt.partition.table.qualified_name
    if receipt.fingerprint is not None:
        attributes["fingerprint"] = receipt.fingerprint
    if receipt.record_count is not None:
        attributes["recordCountQuality"] = receipt.record_count.quality.value
        if receipt.record_count.value is not None:
            attributes["recordCount"] = receipt.record_count.value

    return attributes


def _evidence_attributes(receipt: Receipt) -> dict[str, TableAttributeValueTypeDef]:
    attributes: dict[str, TableAttributeValueTypeDef] = {}
    if receipt.sequencer is not None:
        attributes[WRITE_SEQUENCER] = receipt.sequencer.value
    if receipt.last_modified is not None:
        attributes[WRITE_LAST_MODIFIED] = epoch_seconds(receipt.last_modified)

    return attributes


def _intended_receipt_map(receipt: Receipt) -> TableAttributeValueTypeDef:
    intended: dict[str, TableAttributeValueTypeDef] = {
        "status": receipt.status.value,
        "object": encode_object(receipt.version),
        **_outcome_attributes(receipt),
        **_evidence_attributes(receipt),
    }
    if receipt.write_ordinal != 0:
        intended[WRITE_ORDINAL] = receipt.write_ordinal
    if receipt.completed_at is not None:
        intended[COMPLETED_AT] = timestamp_text(receipt.completed_at)

    return intended


def _completion(
    receipt: Receipt, mark: _WriteMark, completed_at: datetime, ttl: timedelta
) -> _UpdateExpression:
    completed_text = timestamp_text(completed_at)
    update = _UpdateExpression()
    update.assign("status", receipt.status.value)
    _assign_object_metadata(update, receipt.version)
    mark.record_in(update)
    update.assign("updatedAt", completed_text)
    update.assign(EXPIRY, _expiry_seconds(completed_at + ttl))
    for attribute, value in _outcome_attributes(receipt).items():
        update.assign(attribute, value)
    if receipt.table is None:
        update.remove("table", "gsi1pk", "gsi1sk")
    else:
        _assign_index(update, receipt, receipt.table, completed_text)
    update.remove("token", "leaseUntil", PENDING_ENVELOPES, INTENDED_RECEIPT)

    return update


def _staging(compressed: bytes, intended: Receipt | None) -> _UpdateExpression:
    update = _UpdateExpression()
    update.assign("status", ReceiptStatus.PUBLISHING.value)
    update.assign(PENDING_ENVELOPES, compressed)
    if intended is None:
        update.remove(INTENDED_RECEIPT)
    else:
        update.assign(INTENDED_RECEIPT, _intended_receipt_map(intended))

    return update


def _release() -> _UpdateExpression:
    update = _UpdateExpression()
    update.remove("token", "leaseUntil")

    return update


def _reopening(table: TableRef | None) -> _UpdateExpression:
    update = _UpdateExpression()
    update.assign("status", ReceiptStatus.PROCESSING.value)
    if table is not None:
        update.assign("gsi1pk", _index_partition(table, REOPENED_INDEX_LABEL))
    update.remove(*REOPENED_REMOVALS)

    return update


def _rewriting(mark: _WriteMark, evidence: WriteEvidence) -> _UpdateExpression:
    update = _UpdateExpression()
    update.assign("status", ReceiptStatus.PROCESSING.value)
    mark.record_in(update)
    update.assign_member_or_remove(
        CLAIMED_OBJECT, "sequencer", _optional_sequencer_text(evidence.sequencer)
    )
    update.assign_member_or_remove(
        CLAIMED_OBJECT, "lastModified", _optional_epoch_seconds(evidence.last_modified)
    )
    update.remove(*REWRITTEN_REMOVALS)
    update.increase(WRITE_ORDINAL, 1)

    return update


def _item_before_refusal(
    version: ObjectVersion, response: Mapping[str, object]
) -> dict[str, object] | None:
    raw_item = response.get("Item")
    if not isinstance(raw_item, Mapping):
        return None
    try:
        return dict(TypeDeserializer().deserialize({"M": raw_item}))
    except ArithmeticError as error:
        raise item_error(_item_key(version), error) from error


def _refused_claim(version: ObjectVersion, response: Mapping[str, object]) -> Claim:
    stored = _item_before_refusal(version, response)
    status = None if stored is None else stored.get("status")
    if stored is None or not isinstance(status, str) or status not in FINAL_STATUSES:
        return Claim.busy(version)

    return Claim.finalized(version, final_receipt=_final_receipt_in(stored))


def _conditional_update(
    version: ObjectVersion, update: _UpdateExpression, condition: ConditionBase
) -> UpdateItemInputTableUpdateItemTypeDef:
    expressions = RequestExpressions(update.names, update.values)

    return {
        "Key": _item_key(version),
        "UpdateExpression": update.text,
        "ConditionExpression": expressions.condition(condition),
        "ExpressionAttributeNames": expressions.names,
        "ExpressionAttributeValues": expressions.values,
    }


def _consistent_read(
    version: ObjectVersion, attributes: Sequence[str]
) -> GetItemInputTableGetItemTypeDef:
    names = {f"#{attribute}": attribute for attribute in attributes}

    return {
        "Key": _item_key(version),
        "ConsistentRead": True,
        "ProjectionExpression": ", ".join(["pk", "sk", *names]),
        "ExpressionAttributeNames": names,
    }


class DynamoReceiptStore:
    def __init__(
        self, table: Table, clock: Clock, ttl: timedelta = DEFAULT_TTL
    ) -> None:
        self._table = table
        self._clock = clock
        self._ttl = ttl

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        token = uuid.uuid4().hex
        now = self._now()
        update = _acquisition(version, token, now + lease)
        request = _conditional_update(version, update, _claimable_at(now))
        request["ReturnValues"] = "ALL_NEW"
        request["ReturnValuesOnConditionCheckFailure"] = "ALL_OLD"
        try:
            response = self._table.update_item(**request)
        except (
            self._table.meta.client.exceptions.ConditionalCheckFailedException
        ) as error:
            return _refused_claim(version, error.response)
        except ArithmeticError as error:
            raise item_error(_item_key(version), error) from error

        attributes = response["Attributes"]
        pending = _decode_pending(attributes)

        return decode_item(
            attributes,
            lambda reader: Claim.acquired(
                version,
                token,
                pending,
                _decode_intended_receipt(reader),
                _decode_write_ordinal(reader),
            ),
        )

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        token = _token_of(claim)
        if intended_receipt is not None:
            _require_claimed_version(claim, intended_receipt)
        compressed = _compress_envelopes(pending)
        if len(compressed) > STAGING_LIMIT_BYTES:
            self._refuse_oversized(claim.version, token)
        self._update_held(claim.version, token, _staging(compressed, intended_receipt))

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        token = _token_of(claim)
        _require_claimed_version(claim, receipt)
        stored = self._stored_mark(claim.version)
        mark = stored.raised_by(receipt.evidence)
        update = _completion(receipt, mark, self._now(), self._ttl)
        self._update_held(claim.version, token, update, stored.unchanged())

    def release(self, claim: Claim) -> None:
        self._update_held(claim.version, _token_of(claim), _release())

    def reopen(self, version: ObjectVersion) -> bool:
        stored = self._stored_quarantine(version)
        if stored is None:
            return False
        update = _reopening(stored.table)
        try:
            self._table.update_item(
                **_conditional_update(version, update, _quarantined_in(stored.table))
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False

        return True

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        if not version.generation_can_repeat or _is_blank(evidence):
            return False
        for _ in range(REWRITE_ATTEMPTS):
            stored = self._stored_generation(version)
            if stored is None or not stored.is_rewritten_by(version, evidence):
                return False
            if self._rewritten(version, stored, evidence):
                return True

        raise TransientError(UPDATE_ITEM_OPERATION, CONDITION_FAILED_CODE)

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]:
        _require_positive_limit(limit)
        items = paged_items(self._table, _listing_request(table, status.value, limit))

        return islice((_receipt_in(table, item) for item in items), limit)

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        items = paged_items(
            self._table, _listing_request(table, REOPENED_INDEX_LABEL, None)
        )

        return tuple(
            sorted((_claimed_version_in(item) for item in items), key=_listing_order)
        )

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts:
        generations = [
            _generation_in(item)
            for item in paged_items(self._table, _object_request(key))
        ]

        return ObjectReceipts(
            final=tuple(item for item in generations if isinstance(item, Receipt)),
            in_flight=tuple(
                item for item in generations if isinstance(item, ObjectVersion)
            ),
        )

    def _now(self) -> datetime:
        return self._clock.now().astimezone(UTC)

    def _update_held(
        self,
        version: ObjectVersion,
        token: str,
        update: _UpdateExpression,
        unchanged: ConditionBase | None = None,
    ) -> None:
        condition = _held_by(token)
        if unchanged is not None:
            condition = condition & unchanged
        try:
            self._table.update_item(**_conditional_update(version, update, condition))
        except (
            self._table.meta.client.exceptions.ConditionalCheckFailedException
        ) as error:
            raise ReceiptFenced(version) from error

    def _read_item(
        self, version: ObjectVersion, attributes: Sequence[str]
    ) -> Mapping[str, object] | None:
        try:
            response = self._table.get_item(**_consistent_read(version, attributes))
        except ArithmeticError as error:
            raise item_error(_item_key(version), error) from error

        return response.get("Item")

    def _stored_mark(self, version: ObjectVersion) -> _WriteMark:
        stored = self._read_item(version, MARK_ATTRIBUTES)
        if stored is None:
            return _WriteMark()

        return decode_item(stored, _decode_write_mark)

    def _stored_generation(self, version: ObjectVersion) -> _StoredGeneration | None:
        stored = self._read_item(version, GENERATION_ATTRIBUTES)
        if stored is None:
            return None

        return decode_item(stored, _decode_stored_generation)

    def _rewritten(
        self, version: ObjectVersion, stored: _StoredGeneration, evidence: WriteEvidence
    ) -> bool:
        update = _rewriting(stored.mark.raised_by(evidence), evidence)
        try:
            self._table.update_item(
                **_conditional_update(version, update, stored.unchanged())
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False

        return True

    def _stored_quarantine(self, version: ObjectVersion) -> _Quarantine | None:
        response = self._table.get_item(
            Key=_item_key(version),
            ConsistentRead=True,
            ProjectionExpression="pk, sk, #status, #table",
            ExpressionAttributeNames={"#status": "status", "#table": "table"},
        )
        stored = response.get("Item")
        if stored is None:
            return None
        status, table = decode_item(
            stored, lambda reader: (reader.text("status"), _stored_table(reader))
        )
        if status != ReceiptStatus.QUARANTINED.value:
            return None

        return _Quarantine(table)

    def _refuse_oversized(self, version: ObjectVersion, token: str) -> NoReturn:
        response = self._table.get_item(
            Key=_item_key(version),
            ConsistentRead=True,
            ProjectionExpression="#token",
            ExpressionAttributeNames={"#token": "token"},
        )
        if response.get("Item", {}).get("token") != token:
            raise ReceiptFenced(version)

        raise StagedEnvelopesTooLarge(version)
