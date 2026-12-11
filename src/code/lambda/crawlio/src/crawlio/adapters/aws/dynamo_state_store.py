from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, cast

from boto3.dynamodb.conditions import Attr, ConditionBase, Key

from crawlio.adapters.aws.dynamo_expressions import RequestExpressions
from crawlio.adapters.aws.dynamo_item_reader import (
    ItemReader,
    decode_item,
    decode_object_version,
    encode_object,
)
from crawlio.adapters.aws.dynamo_items import paged_items, timestamp_text
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin, Provenance
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import HiveType, HiveTypeParser
from crawlio.domain.identity import ObjectVersion, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ArchivedSnapshot,
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
    RunKind,
    RunRecord,
    RunSummary,
    SnapshotRef,
    StateError,
)

if TYPE_CHECKING:
    from botocore.exceptions import ClientError
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        PutTypeDef,
        QueryInputTableQueryTypeDef,
        TableAttributeValueTypeDef,
        TransactWriteItemTypeDef,
    )

    StoredItem = dict[str, TableAttributeValueTypeDef]

TABLE_KEY_PREFIX = "TABLE#"
PARTITION_KEY_PREFIX = "PART#"
RUN_KEY_PREFIX = "RUN#"
RUN_SORT_KEY = "SUMMARY"
SCHEMA_SORT_PREFIX = "SCHEMA#"
CHANGE_SORT_PREFIX = "CHANGE#"
CHANGE_GUARD_SORT_PREFIX = "CHANGEID#"
STATUS_INDEX_PREFIX = "STATUS#"
PARTITION_PATH_SEPARATOR = "/"
ITEM_IS_ABSENT = "attribute_not_exists(pk)"
CONDITION_FAILED = "ConditionalCheckFailed"
TYPE_PARSER = HiveTypeParser()


@dataclass(frozen=True, slots=True)
class RememberedSchema:
    schema: Schema
    first_seen: ObjectVersion
    at: datetime


def _table_key(ref: TableRef) -> str:
    return f"{TABLE_KEY_PREFIX}{ref.qualified_name}"


def _partition_table_key(ref: TableRef) -> str:
    return f"{PARTITION_KEY_PREFIX}{ref.qualified_name}"


def _schema_sort_key(fingerprint: str) -> str:
    return f"{SCHEMA_SORT_PREFIX}{fingerprint}"


def _run_key(run_id: str) -> str:
    return f"{RUN_KEY_PREFIX}{run_id}"


def _encode_column(column: Column) -> dict[str, str]:
    encoded = {"name": column.name, "type": column.type.render()}
    if column.comment is not None:
        encoded["comment"] = column.comment

    return encoded


def _encode_schema_change(change: SchemaChange) -> dict[str, str]:
    encoded = {"kind": change.kind.value, "path": change.path}
    if change.catalog_type is not None:
        encoded["catalogType"] = change.catalog_type.render()
    if change.observed_type is not None:
        encoded["observedType"] = change.observed_type.render()

    return encoded


def _encode_resolved_change(resolved: ResolvedChange) -> dict[str, str]:
    encoded = _encode_schema_change(resolved.change)
    encoded["requested"] = resolved.requested.value
    encoded["effective"] = resolved.effective.value
    if resolved.reason is not None:
        encoded["reason"] = resolved.reason

    return encoded


def _encode_provenance(provenance: Provenance) -> dict[str, str]:
    return {
        "mode": provenance.mode.value,
        "origin": provenance.origin.value,
        "correlationId": provenance.correlation_id,
    }


def _landing_attributes(change: ChangeRecord) -> StoredItem:
    attributes: StoredItem = {}
    if change.provenance is not None:
        attributes["provenance"] = _encode_provenance(change.provenance)
    if change.base_change_id is not None:
        attributes["baseChangeId"] = change.base_change_id
    if change.base_fingerprint is not None:
        attributes["baseFingerprint"] = change.base_fingerprint

    return attributes


def _snapshot_attributes(snapshot: SnapshotRef | None) -> StoredItem:
    if isinstance(snapshot, InlineSnapshot):
        return {"previousTableInput": snapshot.compressed}
    if isinstance(snapshot, ArchivedSnapshot):
        return {"previousTableInputUri": snapshot.uri}

    return {}


def _schema_item(
    ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
) -> StoredItem:
    return {
        "pk": _table_key(ref),
        "sk": _schema_sort_key(schema.fingerprint()),
        "columns": [_encode_column(column) for column in schema.columns],
        "firstSeenAt": timestamp_text(at),
        "firstSeenObject": encode_object(first_seen),
    }


def _change_item(change: ChangeRecord) -> StoredItem:
    created_at = timestamp_text(change.created_at)
    item: StoredItem = {
        "pk": _table_key(change.table),
        "sk": f"{CHANGE_SORT_PREFIX}{created_at}#{change.id}",
        "changeId": change.id,
        "status": change.status.value,
        "changes": [_encode_resolved_change(entry) for entry in change.changes],
        "observedFingerprint": change.observed_fingerprint,
        "sampleObject": encode_object(change.sample_object),
        "createdAt": created_at,
        "gsi1pk": f"{STATUS_INDEX_PREFIX}{change.status.value}",
        "gsi1sk": created_at,
    }
    if change.base_version_id is not None:
        item["baseVersionId"] = change.base_version_id
    if change.target_fingerprint is not None:
        item["targetFingerprint"] = change.target_fingerprint
    item.update(_snapshot_attributes(change.previous_snapshot))
    item.update(_landing_attributes(change))

    return item


def _change_guard_item(change: ChangeRecord) -> StoredItem:
    return {
        "pk": _table_key(change.table),
        "sk": f"{CHANGE_GUARD_SORT_PREFIX}{change.id}",
        "changeId": change.id,
        "createdAt": timestamp_text(change.created_at),
    }


def _item_for_resource_client(item: StoredItem) -> Mapping[str, AttributeValueTypeDef]:
    return cast("Mapping[str, AttributeValueTypeDef]", item)


def _unconditional_put(table_name: str, item: StoredItem) -> PutTypeDef:
    return {"TableName": table_name, "Item": _item_for_resource_client(item)}


def _put_only_if_absent(table_name: str, item: StoredItem) -> TransactWriteItemTypeDef:
    put = _unconditional_put(table_name, item)
    put["ConditionExpression"] = ITEM_IS_ABSENT

    return {"Put": put}


def _put_guard_unless_created_otherwise(
    table_name: str, change: ChangeRecord
) -> TransactWriteItemTypeDef:
    expressions = RequestExpressions()
    put = _unconditional_put(table_name, _change_guard_item(change))
    put["ConditionExpression"] = expressions.condition(
        Attr("pk").not_exists()
        | Attr("createdAt").eq(timestamp_text(change.created_at))
    )
    put["ExpressionAttributeNames"] = expressions.names
    put["ExpressionAttributeValues"] = cast(
        "Mapping[str, AttributeValueTypeDef]", expressions.values
    )

    return {"Put": put}


def _recording_transaction(
    table_name: str, change: ChangeRecord
) -> list[TransactWriteItemTypeDef]:
    return [
        {"Put": _unconditional_put(table_name, _change_item(change))},
        _put_guard_unless_created_otherwise(table_name, change),
    ]


def _adding_transaction(
    table_name: str, change: ChangeRecord
) -> list[TransactWriteItemTypeDef]:
    return [
        _put_only_if_absent(table_name, item)
        for item in (_change_item(change), _change_guard_item(change))
    ]


def _failed_a_condition(error: ClientError) -> bool:
    response: Mapping[str, object] = error.response
    reasons = response.get("CancellationReasons")

    return isinstance(reasons, list) and any(
        isinstance(reason, Mapping) and reason.get("Code") == CONDITION_FAILED
        for reason in reasons
    )


def _partition_item(state: PartitionState) -> StoredItem:
    item: StoredItem = {
        "pk": _partition_table_key(state.partition.table),
        "sk": state.partition.path,
        "partitionKeys": list(state.partition.keys),
        "status": state.status.value,
        "location": state.location.uri,
        "updatedAt": timestamp_text(state.updated_at),
    }
    if state.empty_since is not None:
        item["emptySince"] = timestamp_text(state.empty_since)

    return item


def _encode_run_summary(summary: RunSummary) -> StoredItem:
    encoded: StoredItem = {
        "scope": summary.scope,
        "applied": summary.applied,
        "status": summary.status,
        "succeeded": summary.succeeded,
        "failed": summary.failed,
        "outcomes": dict(summary.outcomes),
    }
    if summary.error is not None:
        encoded["error"] = summary.error
    if summary.cause is not None:
        encoded["cause"] = summary.cause

    return encoded


def _run_item(run: RunRecord) -> StoredItem:
    return {
        "pk": _run_key(run.run_id),
        "sk": RUN_SORT_KEY,
        "kind": run.kind.value,
        "table": run.table.qualified_name,
        "startedAt": timestamp_text(run.started_at),
        "finishedAt": timestamp_text(run.finished_at),
        "summary": _encode_run_summary(run.summary),
    }


def _decode_column(reader: ItemReader) -> Column:
    return Column(
        reader.text("name"),
        TYPE_PARSER.parse(reader.text("type")),
        reader.optional_text("comment"),
    )


def _decode_remembered_schema(reader: ItemReader) -> RememberedSchema:
    schema = Schema(tuple(_decode_column(entry) for entry in reader.entries("columns")))

    return RememberedSchema(
        schema,
        decode_object_version(reader.entry("firstSeenObject")),
        reader.moment("firstSeenAt"),
    )


def _optional_type(
    reader: ItemReader, name: str, parse: Callable[[str], HiveType]
) -> HiveType | None:
    text = reader.optional_text(name)

    return None if text is None else parse(text)


def _decode_schema_change(reader: ItemReader) -> SchemaChange:
    return SchemaChange(
        ChangeKind(reader.text("kind")),
        reader.text("path"),
        _optional_type(reader, "catalogType", TYPE_PARSER.parse),
        _optional_type(reader, "observedType", TYPE_PARSER.parse_evidence),
    )


def _decode_resolved_change(reader: ItemReader) -> ResolvedChange:
    return ResolvedChange(
        _decode_schema_change(reader),
        EvolutionAction(reader.text("requested")),
        EvolutionAction(reader.text("effective")),
        reader.optional_text("reason"),
    )


def _decode_snapshot(reader: ItemReader) -> SnapshotRef | None:
    compressed = reader.optional_bytes("previousTableInput")
    if compressed is not None:
        return InlineSnapshot(compressed)
    uri = reader.optional_text("previousTableInputUri")

    return None if uri is None else ArchivedSnapshot(uri)


def _decode_provenance(reader: ItemReader) -> Provenance:
    return Provenance(
        TableMode(reader.text("mode")),
        EventOrigin(reader.text("origin")),
        reader.text("correlationId"),
    )


def _decode_optional_provenance(reader: ItemReader) -> Provenance | None:
    entry = reader.optional_entry("provenance")

    return None if entry is None else _decode_provenance(entry)


def _decode_change(ref: TableRef, reader: ItemReader) -> ChangeRecord:
    return ChangeRecord(
        id=reader.text("changeId"),
        table=ref,
        status=ChangeStatus(reader.text("status")),
        changes=tuple(
            _decode_resolved_change(entry) for entry in reader.entries("changes")
        ),
        observed_fingerprint=reader.text("observedFingerprint"),
        sample_object=decode_object_version(reader.entry("sampleObject")),
        previous_snapshot=_decode_snapshot(reader),
        created_at=reader.moment("createdAt"),
        base_version_id=reader.optional_text("baseVersionId"),
        target_fingerprint=reader.optional_text("targetFingerprint"),
        provenance=_decode_optional_provenance(reader),
        base_change_id=reader.optional_text("baseChangeId"),
        base_fingerprint=reader.optional_text("baseFingerprint"),
    )


def _decode_partition(ref: TableRef, reader: ItemReader) -> PartitionState:
    values = tuple(reader.text("sk").split(PARTITION_PATH_SEPARATOR))

    return PartitionState(
        PartitionRef(ref, reader.texts("partitionKeys"), values),
        PartitionStatus(reader.text("status")),
        S3Location.parse(reader.text("location")),
        reader.optional_moment("emptySince"),
        reader.moment("updatedAt"),
    )


def _decode_run_summary(reader: ItemReader) -> RunSummary:
    return RunSummary(
        reader.text("scope"),
        reader.flag("applied"),
        reader.text("status"),
        reader.integer("succeeded"),
        reader.integer("failed"),
        reader.counts("outcomes"),
        reader.optional_text("error"),
        reader.optional_text("cause"),
    )


def _decode_run(run_id: str, reader: ItemReader) -> RunRecord:
    return RunRecord(
        run_id,
        RunKind(reader.text("kind")),
        TableRef.parse(reader.text("table")),
        reader.moment("startedAt"),
        reader.moment("finishedAt"),
        _decode_run_summary(reader.entry("summary")),
    )


def _consistent_items(
    table: Table, key_condition: ConditionBase, narrowing: ConditionBase | None
) -> Iterator[Mapping[str, object]]:
    expressions = RequestExpressions()
    request: QueryInputTableQueryTypeDef = {
        "KeyConditionExpression": expressions.key_condition(key_condition),
        "ConsistentRead": True,
    }
    if narrowing is not None:
        request["FilterExpression"] = expressions.condition(narrowing)
    request["ExpressionAttributeNames"] = expressions.names
    request["ExpressionAttributeValues"] = expressions.values

    return paged_items(table, request)


class DynamoStateStore:
    def __init__(self, table: Table) -> None:
        self._table = table

    def remember_schema(
        self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime
    ) -> None:
        try:
            self._table.put_item(
                Item=_schema_item(ref, schema, first_seen, at),
                ConditionExpression=ITEM_IS_ABSENT,
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return

    def remembered_schema(self, table: TableRef, fingerprint: str) -> Schema | None:
        remembered = self.remembered_schema_record(table, fingerprint)

        return None if remembered is None else remembered.schema

    def remembered_schema_record(
        self, ref: TableRef, fingerprint: str
    ) -> RememberedSchema | None:
        item = self._get(_table_key(ref), _schema_sort_key(fingerprint))

        return None if item is None else decode_item(item, _decode_remembered_schema)

    def record_change(self, change: ChangeRecord) -> None:
        try:
            self._write_transaction(_recording_transaction(self._table.name, change))
        except self._table.meta.client.exceptions.TransactionCanceledException as error:
            if _failed_a_condition(error):
                raise StateError(
                    f"change {change.id!r} of {change.table.qualified_name} "
                    f"was already recorded with another creation time"
                ) from error
            raise

    def add_change(self, change: ChangeRecord) -> bool:
        try:
            self._write_transaction(_adding_transaction(self._table.name, change))
        except self._table.meta.client.exceptions.TransactionCanceledException as error:
            if _failed_a_condition(error):
                return False
            raise

        return True

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        matching = self._changes_where(ref, Attr("changeId").eq(change_id))
        first = next(matching, None)

        return None if first is None else self._change(ref, first)

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        narrowing = None if status is None else Attr("status").eq(status.value)

        return (self._change(ref, item) for item in self._changes_where(ref, narrowing))

    def find_partition(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionState | None:
        item = self._get(
            _partition_table_key(ref), PARTITION_PATH_SEPARATOR.join(values)
        )

        return None if item is None else self._partition(ref, item)

    def save_partition(self, state: PartitionState) -> None:
        self._table.put_item(Item=_partition_item(state))

    def partitions_with_status(
        self, ref: TableRef, status: PartitionStatus
    ) -> Iterator[PartitionState]:
        items = _consistent_items(
            self._table,
            Key("pk").eq(_partition_table_key(ref)),
            Attr("status").eq(status.value),
        )

        return (self._partition(ref, item) for item in items)

    def record_run(self, run: RunRecord) -> None:
        self._table.put_item(Item=_run_item(run))

    def find_run(self, run_id: str) -> RunRecord | None:
        item = self._get(_run_key(run_id), RUN_SORT_KEY)

        return None if item is None else self._run(run_id, item)

    def _write_transaction(self, items: list[TransactWriteItemTypeDef]) -> None:
        self._table.meta.client.transact_write_items(TransactItems=items)

    def _get(self, partition_key: str, sort_key: str) -> Mapping[str, object] | None:
        response = self._table.get_item(
            Key={"pk": partition_key, "sk": sort_key}, ConsistentRead=True
        )

        return response.get("Item")

    def _changes_where(
        self, ref: TableRef, narrowing: ConditionBase | None
    ) -> Iterator[Mapping[str, object]]:
        key_condition = Key("pk").eq(_table_key(ref)) & Key("sk").begins_with(
            CHANGE_SORT_PREFIX
        )

        return _consistent_items(self._table, key_condition, narrowing)

    @staticmethod
    def _change(ref: TableRef, item: Mapping[str, object]) -> ChangeRecord:
        return decode_item(item, lambda reader: _decode_change(ref, reader))

    @staticmethod
    def _partition(ref: TableRef, item: Mapping[str, object]) -> PartitionState:
        return decode_item(item, lambda reader: _decode_partition(ref, reader))

    @staticmethod
    def _run(run_id: str, item: Mapping[str, object]) -> RunRecord:
        return decode_item(item, lambda reader: _decode_run(run_id, reader))
