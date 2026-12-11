# crawlio runtime design (v0.1)

How the Python runtime is put together. The binding external contracts are in `interfaces.md`, and the decisions behind them are in `decisions.md`. Design review amendments R1–R11 are listed at the end.

## 1. Flow

```
S3 notification ─► SQS ─► ingest handler ─► S3NotificationDecoder ─► ObjectEvent*
                                              │
                                              ▼
                         IngestService.handle_batch(events)
  resolve ─► claim receipts ─► inspect (bounded thread pool) ─► decide/commit schema per table
         ─► register partitions per table (≤ 100 per call) ─► stage envelopes on receipts
         ─► SinkRouter.publish(all envelopes) ─► complete receipts whose envelopes were all accepted
```

Every side effect sits behind a port. The application layer never imports boto3. Every catalog mutation passes through `OwnedCatalog`.

## 2. Domain additions

| Module | Types |
|---|---|
| `domain/identity.py` | `TableRef(database, name)` with `qualified_name` and `parse("db.table")`; `ObjectKey(bucket, key)` with `uri`; `ObjectVersion(key: ObjectKey, size, etag, sequencer: str \| None, version_id, checksum: ObjectChecksum \| None, last_modified: datetime \| None)` with `generation` (`v:<version_id>` when S3 supplies a real version id, `s:sha256:<checksum>` when the object carries a SHA-256 checksum, otherwise `e:<etag>` with quotes stripped), `generation_can_repeat` (False for a `v:` generation; True for `e:` and `s:`, where an overwrite can bring the same generation back) and `identity` (key and generation); `sequencer` and `last_modified` are metadata only, excluded from equality, hash and generation, and `last_modified` must be aware and is normalised to UTC (`IdentityError` otherwise); `ObjectChecksum(sha256, checksum_type)` with `ChecksumType` (FULL_OBJECT, COMPOSITE; a composite checksum carries a `-N` part count); `Sequencer(value)`: ordered, hex digits only, upper-cased with leading zeros stripped and then left-padded to `SEQUENCER_WIDTH` (32), so `0055aed6` equals `55AED6` and ordering compares the normalised text; blank text, a non-hex character or more than 32 significant digits raise `IdentityError`; sequencers are compared only within one object key, a usage rule that is not enforced; `WriteEvidence(sequencer: Sequencer \| None, last_modified: datetime \| None)`: evidence that a generation was written again, with at least one field set and `last_modified` aware and normalised to UTC; `describes_a_newer_write_than(other)` and `describes_the_same_write_as(other)` compare the sequencers when both have one (never falling through to `last_modified`), otherwise `last_modified` when both have one (strictly later, or equal), otherwise are False; `merged_with(seen)` is specified under `ReceiptStore.complete` in §3 |
| `domain/object_events.py` | `ObjectEventKind` (created, removed, lifecycle_expired); `ObjectEvent(kind, key: ObjectKey, version: ObjectVersion \| None, occurred_at, correlation_id)`; `version` is required for `created` and optional otherwise |
| `domain/catalog.py` | `StorageFormat(input_format, output_format, serde_library, serde_parameters)`; `PartitionIndex(name, keys)`; `CatalogTable(ref, schema, partition_keys, location, storage_format, parameters, version_id, snapshot)` where `snapshot` is the opaque, faithful catalog definition used for rollback and for partition storage descriptors; `owner` property reads `crawlio.owner`; `CHANGE_ID_PARAMETER` is `"crawlio.changeId"` and the `change_id` property returns that parameter raw, so a blank value stays blank and consumers test `is None`; `NewTable(ref, schema, partition_keys, location, storage_format, parameters, partition_index)`; `CatalogPartition(values, location)` |
| `domain/storage_formats.py` | `StorageFormats.for_format(FileFormat) -> StorageFormat` plus `table_parameters(contract)`: parquet = MapredParquetInputFormat/MapredParquetOutputFormat/ParquetHiveSerDe; csv without quoting = TextInputFormat/HiveIgnoreKeyTextOutputFormat/LazySimpleSerDe (`field.delim`, `serialization.format`), csv with quoting = OpenCSVSerde (`separatorChar`, `quoteChar`); json = TextInputFormat/HiveIgnoreKeyTextOutputFormat/`org.openx.data.jsonserde.JsonSerDe`; parameters `classification`, `compressionType`, `typeOfData=file`, `crawlio.owner`, plus `skip.header.line.count` for csv with a header. Only used for tables crawlio creates; existing tables are preserved verbatim (D13). |
| `domain/events.py` | `EventType` StrEnum (PartitionAvailable, SchemaChanged, SchemaChangeProposed, SchemaQuarantined, ObjectRejected, PartitionEmptyCandidate, PartitionRemoved, LayoutViolation); `EventOrigin` (notification, reconcile); `Provenance(mode: TableMode, origin: EventOrigin, correlation_id)`, frozen, rejects a blank `correlation_id` (`EventError`); one frozen dataclass per event with `table`, `occurred_at` and its own fields, plus `event_id` (deterministic sha256 of type and identifying fields) and `detail() -> dict[str, object]`; `RegisteredObject(version, record_count, write_ordinal)`; `RegisteredObject.write_ordinal` and `ObjectRejected.write_ordinal` default to 0 and must be a whole number of at least 0, never a bool (`EventError` otherwise); the object token in a `PartitionAvailable` or `ObjectRejected` event id is the generation when the ordinal is 0 and `"<generation>#w<n>"` when n > 0, so every ordinal-0 id is unchanged, a rewrite of the same generation gets a new id, and `detail()` payloads do not change; a generation literally ending in `#w<n>` would collide, but S3 identifiers never contain `#`; `Envelope` (interfaces §5) with `to_dict()` and `from_dict()`; `EnvelopeFactory(deployment, crawlio_version).wrap(event, mode, origin, correlation_id)` |
| `domain/state.py` | `ChangeStatus` (applying, proposed, quarantined, applied, approved, rejected, rolled_back, superseded; `superseded` is final and is set only after a fresh read proves the update never landed: the catalog `VersionId` still equals the record's `base_version_id` and the catalog fingerprint differs from its `target_fingerprint`, so a record missing either is never superseded; decisions A12.4); `ChangeRecord(id, table, status, changes, observed_fingerprint, sample_object, previous_snapshot: InlineSnapshot \| ArchivedSnapshot \| None, created_at, base_version_id: str \| None, target_fingerprint: str \| None, provenance: Provenance \| None, base_change_id: str \| None, base_fingerprint: str \| None)` where `InlineSnapshot` holds the gzip-compressed snapshot, `ArchivedSnapshot` holds the s3 URI of an archived one, `base_version_id` is the catalog `VersionId` the change was computed against and `target_fingerprint` is the fingerprint of the schema the update writes; `provenance` is the provenance of the record's first emission, `base_change_id` is the `crawlio.changeId` stamp of the table the change was decided on and `base_fingerprint` is that table's schema fingerprint (A12.4); the three default to None, `base_change_id` and `base_fingerprint` are non-blank when present (`StateError`), and a re-record with None clears them; `PartitionStatus` (registered, quarantined, empty_candidate, removed); `PartitionState(partition: PartitionRef, status, location, empty_since, updated_at)`; `ReceiptStatus` (processing, publishing, committed, quarantined, rejected, ignored, superseded, removed); `Claim(version, status: acquired \| busy \| finalized, token, pending: tuple[Envelope, ...], intended_receipt: Receipt \| None, write_ordinal, final_receipt: Receipt \| None)` built with `Claim.acquired(version, token, pending=(), intended_receipt=None, write_ordinal=0)`, `Claim.busy(version)` and `Claim.finalized(version, final_receipt=None)`; only an acquired claim has a non-blank token, pending envelopes, an intended receipt (the receipt staged for `complete`, W6) or a non-zero `write_ordinal` (how many times the generation has been reopened as rewritten; a whole number of at least 0, never a bool); only a finalized claim may carry a `final_receipt`; the intended and final receipts must belong to the claim's own version (same key and generation); `StateError` otherwise; `Receipt(version, status, partition, fingerprint, record_count, table, completed_at, sequencer: Sequencer \| None, last_modified: datetime \| None, write_ordinal)` records a final status only (`ReceiptStatus.is_final`), with a partition of its own table, an aware `completed_at`, an aware `last_modified` that is normalised to UTC, and a `write_ordinal` that defaults to 0 and follows the same rule as the claim's; `Receipt.evidence -> WriteEvidence | None` is its `sequencer` and `last_modified` as write evidence, `None` when it has neither; `Receipt.is_rewritten_by(evidence: WriteEvidence) -> bool` is False when the generation cannot repeat (`v:`); when both the receipt and the evidence have a sequencer it is `evidence.sequencer > receipt.sequencer`; otherwise, when both have `last_modified`, it is `evidence.last_modified > receipt.last_modified`; otherwise False; `ObjectReceipts(final: tuple[Receipt, ...], in_flight: tuple[ObjectVersion, ...])` (R25), what `ReceiptStore.receipts_for_object` returns: both tuples are held in generation order, so equality does not depend on the order an adapter supplies, and `StateError` is raised when versions of more than one object key appear (final and in-flight counted together) or when a generation appears more than once, within a tuple or across both; `RunKind` (reconcile); `RunSummary(scope, applied, status, succeeded, failed, outcomes, error, cause)`; `RunRecord(run_id, kind, table, started_at, finished_at, summary)` |
| `domain/reconcile_plan.py` | `ReconcileAction` (register, mark_empty, remove, report_violation); `ReconcileItem(table, values, action, location, apply)` with `to_dict()`/`from_dict()` |

## 3. Ports (`typing.Protocol`)

Unbounded listings are lazy `Iterator`s that paginate internally. Work that might exceed one Lambda invocation is split into serializable work items (§6), not cursors.

```python
class ObjectStore(Protocol):
    def open(self, version: ObjectVersion) -> ByteSource: ...
    def head(self, version: ObjectVersion, with_checksum: bool = False) -> ObjectVersion: ...
    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]: ...
    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]: ...

class Archive(Protocol):
    def put(self, name: str, payload: bytes) -> str: ...
    def get(self, uri: str) -> bytes: ...

class Catalog(Protocol):
    def get_table(self, ref: TableRef) -> CatalogTable | None: ...
    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None: ...
    def update_schema(self, table: CatalogTable, schema: Schema, *, change_id: str | None = None) -> None: ...
    def restore(self, table: CatalogTable, snapshot: str, *, change_id: str | None = None) -> None: ...
    def get_partitions(self, table: CatalogTable, values: Sequence[PartitionValues]) -> Mapping[PartitionValues, CatalogPartition]: ...
    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]: ...
    def create_partitions(self, table: CatalogTable, partitions: Sequence[CatalogPartition]) -> None: ...
    def delete_partitions(self, table: CatalogTable, values: Sequence[PartitionValues]) -> None: ...

class TableVersions(Protocol):
    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]: ...
    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None: ...

class StateStore(Protocol):
    def remember_schema(self, ref: TableRef, schema: Schema, first_seen: ObjectVersion, at: datetime) -> None: ...
    def record_change(self, change: ChangeRecord) -> None: ...
    def add_change(self, change: ChangeRecord) -> bool: ...
    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None: ...
    def changes(self, ref: TableRef, status: ChangeStatus | None = None) -> Iterator[ChangeRecord]: ...
    def find_partition(self, ref: TableRef, values: PartitionValues) -> PartitionState | None: ...
    def save_partition(self, state: PartitionState) -> None: ...
    def partitions_with_status(self, ref: TableRef, status: PartitionStatus) -> Iterator[PartitionState]: ...
    def record_run(self, run: RunRecord) -> None: ...
    def find_run(self, run_id: str) -> RunRecord | None: ...

class ReceiptStore(Protocol):
    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim: ...
    def stage(self, claim: Claim, pending: Sequence[Envelope], intended_receipt: Receipt | None = None) -> None: ...
    def complete(self, claim: Claim, receipt: Receipt) -> None: ...
    def release(self, claim: Claim) -> None: ...
    def receipts_for_table(self, table: TableRef, status: ReceiptStatus, limit: int | None = None) -> Iterator[Receipt]: ...
    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts: ...
    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]: ...
    def reopen(self, version: ObjectVersion) -> bool: ...
    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool: ...

class EventSink(Protocol):
    @property
    def name(self) -> str: ...
    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult: ...

class Clock(Protocol):
    def now(self) -> datetime: ...

class MessageVisibility(Protocol):
    def postpone(self, delays: Mapping[MessageHandle, timedelta]) -> frozenset[MessageHandle]: ...

class InvocationDeadline(Protocol):
    def remaining(self) -> timedelta: ...
```

`PartitionValues = tuple[str, ...]`. `PublishResult(failed_ids: frozenset[str])`. Port errors: `CatalogConflict` (stale `VersionId`), `NotOwned`, `ReceiptFenced` (token mismatch), `StagedEnvelopesTooLarge` (from `ReceiptStore.stage`: more envelopes than the store can hold, checked after the token, so a stale holder still gets `ReceiptFenced`; `InMemoryReceiptStore` limits their count, `DynamoReceiptStore` their compressed size), `ObjectGenerationChanged` (from `ByteSource`), `ObjectRemoved` (from `ByteSource`; a pinned object is gone: NoSuchVersion, NoSuchKey, or a 404 HEAD), `TransientError(operation, error_code)` (throttles, 5xx and timeouts after the SDK retries are exhausted; Step Functions matches the class name), `OperatorActionRequired(operation, error_code)` (auth and configuration errors). `MessageHandle(receipt_handle, receive_count)`; delays are bounded to 12 h by `bounded_postponement`, and negative delays raise `MessageVisibilityError`.

Port semantics:
- `Catalog.update_schema` replaces only the columns. It sends the table's `version_id` as `VersionId`, always sets `SkipArchive=True`, and preserves every other field verbatim.
- `create_table`, `update_schema` and `restore` take a keyword `change_id` (A12.4):
  - The `crawlio.changeId` stamp is set to it in the same write, the conditional create or the `VersionId`-fenced update, overriding the value carried by the input (`NewTable.parameters`, the table's parameters or the snapshot's). Every other parameter stays verbatim, and a failed write changes neither the schema nor the stamp.
  - `None` writes the parameters verbatim from the input, as an external writer would. It exists for seeding and for simulating an external writer; application code never passes it, because `OwnedCatalog` requires an id.
  - A blank id raises `CatalogError` before the conflict or version-fence check.
  - Partition writes carry no stamp.
- `create_partitions` copies the table snapshot's whole `StorageDescriptor`, including columns, SerDe and parameters, and replaces only `Location`. It sends batches of at most 100 and treats AlreadyExists as success.
- `delete_partitions` treats EntityNotFound as success.
- `StateStore.add_change` writes only if no record exists for (table, change id), returns True if it wrote and False otherwise, never overwrites, and is atomic (one winner under concurrent adds). `record_change` remains an upsert, except that `created_at` is immutable per (table, change id): it is compared as an instant, via UTC, so offset and fold do not matter. A different instant raises `StateError` and changes nothing; the same instant in any offset replaces the record.
- `StateStore.record_run` upserts by `run_id`, the Step Functions execution ARN, so a redriven run replaces its summary. Both timestamps are aware, with `finished_at` not before `started_at`. Counts are non-negative. `error` and `cause` are each optional and non-blank. It is stored as the §4 `RUN#<run_id>`/`SUMMARY` item.
- `ReceiptStore.claim`:
  - `finalized` if the receipt for this generation is completed. The claim carries that final receipt (`Claim.final_receipt`), stamped as the listings stamp it.
  - `busy` if another holder's lease is live.
  - Otherwise `acquired` with a fresh token. This includes a receipt that is `publishing`; it comes back with its staged `pending` envelopes and its staged `intended_receipt`, and with the stored `write_ordinal` (0 until a rewrite).
  - Only an acquired claim changes the stored version that `receipts_for_object` reports for the generation (the latest acquired claim wins); a `busy` or `finalized` claim changes nothing.
- `stage`, `complete` and `release` are conditional on the token and raise `ReceiptFenced` on mismatch.
- `stage(claim, pending, intended_receipt=None)` replaces both the pending envelopes and the intended receipt, so `None` clears the intent. An intended receipt for another generation than `claim.version` raises `ReceiptFenced`, as `complete` does.
- `complete` stores the receipt stamped with `completed_at` and with the stored `write_ordinal`, ignoring the ordinal the caller passed. It clears the pending envelopes and the intended receipt. The stored evidence never regresses:
  - Each generation keeps one evidence mark: the `WriteEvidence` of the newest write seen, never a field-wise blend of different writes. A receipt without evidence leaves it alone.
  - `WriteEvidence.merged_with(seen)` raises the mark. The first evidence seen is taken exactly; after that:
    - Both carry a sequencer: the sequencers decide. A newer one replaces the mark exactly, so a field the newer write lacks becomes `None`. Equal sequencers are the same write: a missing moment is filled and the later moment wins. An older one keeps the mark.
    - The mark has a sequencer and `seen` has none: the moment decides. A strictly later moment replaces the mark, giving `(None, t)`; otherwise the mark is kept.
    - The mark has no sequencer: the moment decides and the mark never gains a sequencer. A strictly later moment gives `(None, seen.last_modified)`; otherwise the mark is kept.
    - Incomparable evidence keeps the mark.
    - The merge is therefore not commutative when exactly one side lacks a sequencer: `(None, t)` merged with `(s, t)` is `(None, t)`, while `(s, t)` merged with `(None, t)` is `(s, t)`.
  - Only an accepted `complete` and a successful `reopen_rewritten` raise the mark. Refused calls (`ReceiptFenced`, a refused rewrite), quarantine `reopen`, a takeover claim and `release` leave it alone.
  - `complete` records the caller's receipt with `sequencer` and `last_modified` both replaced by the mark's, `None` included. `status` and every other field are the caller's. A receipt completed after a rewrite without evidence therefore shows the mark, so newer evidence can rewrite it again.
  - Listings, `receipts_for_object.final` and `Claim.final_receipt` show those values, and `reopen_rewritten` decides against them.
  - Why: one announcement per S3 write, whatever the order in which its notification and HEAD deliveries arrive. A stale redelivery that completes after a rewrite cannot let the rewrite's own notification rewrite again, and a blend of two writes' fields cannot make a later delivery of the same write look newer.
  - Moment-only channel: a sequencer is trusted only when compared with another sequencer (or when nothing was seen before), because ingest pairs a notification's sequencer with a fresh read's `last_modified`, so a caller's pair can describe two writes. Once a generation's mark has no sequencer, every delivery is judged by its read's `last_modified` and only a strictly later moment announces. The guarantee is at most one announcement per S3 write; one read that already covers several writes may coalesce them.
  - Known limits:
    - Two writes in the same `last_modified` second, with a sequencer on only one side, are indistinguishable, and so are any two writes of a moment-only generation.
    - Sequencer-only and moment-only evidence are incomparable, so a later write seen only by HEAD (no sequencer) against a sequencer-only mark is not detected.
- `ReceiptStore.receipts_for_table` lists newest first; receipts with the same `updatedAt` have no defined order.
- `ReceiptStore.receipts_for_object(key)` (R25) is a read with no side effects. It covers every generation ever claimed for exactly that bucket and key, and returns an empty `ObjectReceipts` for an unknown key:
  - `final` holds the receipt of every completed generation, stamped exactly as `receipts_for_table` stamps it, including the evidence mark's `sequencer` and `last_modified` (see `complete`) and `write_ordinal`.
  - `in_flight` holds the stored typed `ObjectVersion` of every generation without a final receipt: a live lease, an expired lease, a released claim, a staged (`publishing`) claim, or a reopened receipt. That version comes from the latest acquired claim.
  - After a successful `reopen_rewritten`, the in-flight version carries the evidence: its `sequencer` is the evidence sequencer's value and its `last_modified` is the evidence's, each `None` when the evidence lacks it, and every other field comes from the stored version. This lasts until the next acquired claim replaces it with the claim's own version. A final receipt's `sequencer` and `last_modified` come from the generation's evidence mark (see `complete`), not from the in-flight version.
- `ReceiptStore.reopen(version)` (quarantine readmission) returns True only when the generation's final receipt is `quarantined`. The generation then goes in flight, unleased and claimable, with its pending envelopes and intended receipt cleared and its `write_ordinal` and evidence mark unchanged, and the store remembers the receipt's table for `reopened_for_table`. Otherwise it is a no-op returning False.
- `ReceiptStore.reopened_for_table(table)` (R26) is a read with no side effects. It returns the typed version, as `receipts_for_object.in_flight` reports it, of every generation that `reopen` reopened for a receipt of that table and that has not been completed since, sorted by (object URI, generation). A readmission that crashed after `reopen`, or whose ingest returned `retry`, therefore finds its stranded generations on a rerun.
  - A generation stays listed through any number of claims, through `stage`, `release` and lease expiry, and through refused stale-holder calls.
  - It leaves the list when `complete` stores a final receipt of any status. A receipt completed as `quarantined` again is listed by `receipts_for_table(table, quarantined)` again, and a later `reopen` lists it once.
  - It never lists another table's generations, generations that were never reopened, a refused `reopen` (unknown, in flight, or not `quarantined`), a reopened receipt that has no table, or a `reopen_rewritten`. The stranded claims of a rewrite are found through `receipts_for_object`.
- `ReceiptStore.reopen_rewritten(version, evidence)` (A2, a rewrite of a repeated generation) is atomic: of concurrent identical calls exactly one returns True. It returns True only when the generation has a final receipt of any status, `committed` included, and `receipt.is_rewritten_by(evidence)` holds, where the receipt is the final receipt as it shows the evidence mark. The generation then moves from `final` to `in_flight`, unleased and claimable, with its pending envelopes and intended receipt cleared, its stored `write_ordinal` up by 1, its evidence mark raised by the evidence (`merged_with`) and its in-flight version carrying the evidence as described under `receipts_for_object`. The record is kept, never deleted. Otherwise it is a no-op returning False and leaves the mark unchanged: unknown generation, already in flight, evidence not newer than the final receipt's, or a `v:` generation.
- Fault injection (`adapters/faults`) names the receipt calls `receipts.claim`, `receipts.stage`, `receipts.complete`, `receipts.release`, `receipts.reopen` and `receipts.reopen_rewritten`, which are writes (`WRITE_CALLS`), and `receipts.receipts_for_table`, `receipts.receipts_for_object` and `receipts.reopened_for_table`, which are reads.
- Removal events never use receipts; they are idempotent.
- `ByteSource.read_range` raises a port error for a range outside the object; inspectors clamp their own ranges to `size`. `ByteSource.last_modified` is `None` until the first successful read, then the `LastModified` of the generation that served that read as an aware UTC datetime in whole seconds; the first read wins and later reads never change it.
- `MessageVisibility.postpone` returns the handles it could not postpone, never raises for a single entry, and validates every delay before applying any. `MAXIMUM_POSTPONEMENT` (12 h) is an upper bound: SQS caps a message's total visibility at 12 h from receipt, so a long postponement of a message received a while ago can come back in the unpostponed set. Callers keep postponements well below the cap.
- `InvocationDeadline.remaining` is never negative; the invocation sets it and AWS adapters use it to cap retries.

## 4. Adapters

- `adapters/memory/`: one in-memory implementation per port, used by every application test and by dry runs. It includes:
  - `InMemoryCatalog`, which enforces `VersionId`, can be told to raise one conflict and applies the `change_id` stamp in the same revision as the write (one version step per write).
  - `RecordingSink`, and `FailingSink` (fails all ids or selected ids).
  - `ManualClock`.
  - `InMemoryMessageVisibility`, which can refuse chosen handles, and `ClockDeadline`, which follows a `Clock`.
  - `InMemoryObjectStore(versioned=False, clock=None)`: `versioned` keeps every write and delete marker and assigns version ids.
    - `put` stamps `last_modified` from the clock in UTC, truncated to whole seconds like S3, so two writes in the same second carry equal values (a documented limit). Without a clock every write is stamped `UNCLOCKED_LAST_MODIFIED` (1970-01-01T00:00:00Z).
    - `put`, `head` and `list_objects` all report the stored object's `last_modified`. A rewrite gets a new one, and `head` still preserves the caller's `sequencer`.
    - `open` returns a `StoredObjectSource` whose `last_modified` is `None` until the first successful `read_range`. A failed read (`InvalidByteRange`, `ObjectGenerationChanged`, `ObjectRemoved`) never sets it. After that read it holds the `last_modified` of the stored generation that served it, aware UTC in whole seconds, and the first read wins: it never changes, even if a later range is served by a rewritten generation with identical bytes in etag mode.
    - Every range of a 0-byte object is invalid, so such an object is never read and its source reports `None`, a documented limit.
  - `InMemoryReceiptStore(clock, max_staged_envelopes=None)`, which implements the §3 `ReceiptStore` semantics with one record per (object URI, generation) and takes lease and completion times from the `Clock`. Staging more than `max_staged_envelopes` raises `StagedEnvelopesTooLarge`. Each record also holds the single evidence mark of §3 (`complete`), so the stored evidence never regresses and never blends two writes.
  - `InMemoryStateStore`, whose `record_change` keeps `created_at` immutable per (table, change id) as in §3: it compares instants via UTC and raises `StateError`, changing nothing, for a different instant. `add_change` is unchanged.
- `adapters/aws/`:

  | Adapter | Behaviour |
  |---|---|
  | `S3ObjectStore` | ETag-pinned `Range` + `IfMatch` reads; `PreconditionFailed` -> `ObjectGenerationChanged` |
  | `S3Archive` | |
  | `GlueCatalog` | |
  | `GlueTableVersions` | |
  | `DynamoStateStore` | |
  | `DynamoReceiptStore` | Conditional writes per interfaces §4 |
  | `EventBridgeSink` | Batches of 10; reports per-entry failures |
  | `LogSink` | |
  | `S3NotificationDecoder` | Direct S3, SNS-wrapped, and EventBridge `Object Created`/`Object Deleted`; ignores `s3:TestEvent`; URL-decodes S3 notification keys |

  Tested with moto, or with botocore `Stubber` where moto lacks a feature (e.g. `VersionId` enforcement).
- `OwnedCatalog(catalog, deployment)`: a decorator implementing `Catalog`. Every mutation raises `NotOwned` unless the target table's `crawlio.owner` equals the deployment. `create_table` requires that `NewTable.parameters` carries the owner. `create_table`, `update_schema` and `restore` require the keyword `change_id` (a `str`, never `None`) and pass it through; the ownership check still comes before the write.

## 5. Application

| Service | Responsibility |
|---|---|
| `InspectorFactory` | `for_contract(contract) -> FileInspector` |
| `TableCache` | Per-invocation cache of `CatalogTable`s; refreshed after crawlio's own commit or a `CatalogConflict`. |
| `SchemaCommitter` | `commit(contract, table, observed, sample) -> SchemaCommit(decision, table, events)`. Decisions are memoised per (table, fingerprint, `version_id`). Before an update it writes a `ChangeRecord` with status `applying` and the previous snapshot: gzip-compressed inline, or in the `Archive` when larger than 300 KB. It then updates with CAS (reload and re-decide on `CatalogConflict`, at most 3 attempts) and marks the change `applied`. An `applying` change whose observed fingerprint already matches the catalog is resumed: it is marked `applied` and `SchemaChanged` is emitted again with the same id. Bootstrap creates the table plus the partition index. Proposed and quarantined decisions record a change without mutating the catalog. |
| `PartitionRegistrar` | `register(table, paths) -> tuple[PartitionPath, ...]` (newly created). One `get_partitions` and one `create_partitions` per table per batch. |
| `IngestService` | `handle_batch(events) -> Mapping[ObjectEvent, IngestOutcome]`, staged as in §1. Outcomes by A9 disposition. Retry: `retry` (`TransientError` or any unclassified failure), `busy` (another invocation holds a live claim). Poison: `poisoned` (`OperatorActionRequired` in any step, publish included, or `StagedEnvelopesTooLarge` when staging); the claim is released. Terminal: `ignored`, `duplicate`, `registered`, `quarantined`, `rejected`, `not_owned`, `layout_violation`, `marked_empty`, `removed`, `superseded`, `object_removed`. `ObjectGenerationChanged` gives `superseded` and `ObjectRemoved` gives `object_removed`: after the claim the claim completes with a `superseded` / `removed` receipt, before it there is no receipt. Neither writes the catalog, stages or publishes, and a redelivery of a receipted one is `duplicate`. For sha256 contracts a notification carrying a sequencer first reads `receipts_for_object`, before any HEAD. A stored generation matches on the same key, etag, versionId (when notified) and an equal sequencer, valid on both sides. A final match is `duplicate`; an in-flight match is claimed as stored, with no HEAD. Etag mode and a missing sequencer make no lookup; no match goes HEAD then claim. A finalized claim of an unversioned (`e:`/`s:`) generation reopens via `reopen_rewritten` only on evidence of a newer write: the notified sequencer against the stored one (no S3 call), else the LastModified of a plain HEAD (etag) or the identify HEAD (sha256). No comparable evidence, a HEAD raising `ObjectRemoved` / `ObjectGenerationChanged`, or a lost reopen stays `duplicate`. A won reopen claims again with the next `write_ordinal`, which goes into receipts and `#w<n>` event ids. Receipts carry sequencer, fenced `last_modified` and `write_ordinal`; `rejected` takes `FencedRejection.last_modified` (checksum-missing: the identify HEAD's). A claim that comes back with `pending` envelopes skips straight to publishing. Before publishing, envelopes are staged on the receipt. A receipt completes only when every envelope it staged was accepted by every matching route. Otherwise the outcome is `retry`, or `poisoned` if a sink raised `OperatorActionRequired`. Either way the claim is released and the receipt stays `publishing` with its staged envelopes and intended receipt, so a redelivery replays them. The receipt it will complete with is staged as the intended receipt alongside the envelopes. A resumed claim replays the staged envelopes unchanged and completes with it, even if the object has since changed. `republish(versions) -> Mapping[ObjectVersion, RepublishOutcome]` resumes staged `publishing` receipts without an S3 event, through the same resume steps (replay, one detailed publish with `PartitionAvailable` last, retry or give-up, `confirm_delivered`, complete). Each distinct version is claimed once, in input order; there is no HEAD, object read, inspection, catalog or registrar write, `reopen_rewritten`, `receipts_for_object` or `committer.commit`. Staged envelopes go out unchanged (never rewrapped, no operator provenance) and the receipt is the staged intent, else the one a redelivery infers from them. Outcomes: `republished`; `already_final` (finalized, untouched); `busy` (live claim of another worker, untouched); `not_staged` (acquired with nothing staged: the claim is released); `failed` (a sink refused any of its envelopes, or any exception for that version, claim included: the claim is released and the receipt stays `publishing` with its staged envelopes and intent). One version failing never stops the others. |
| `PartitionRemoval` | removed: if the partition directory has no data objects -> `empty_candidate` + `PartitionEmptyCandidate`. lifecycle_expired: if empty -> delete partition + `removed` + `PartitionRemoved`. |
| `ReconcilePlanner` | `plan(contract, scope) -> Iterator[ReconcileItem]`. Walks the layout one level at a time with `list_prefixes` (it never lists a whole table's objects), limited to the `scope` window (`lookback` duration, or all), and diffs the directories against catalog partitions. Produces: `register` (missing partition), `mark_empty`/`remove` (catalog partition without a directory; `remove` once the grace period has elapsed), and `report_violation`. |
| `PartitionRepair` | `apply(item) -> RepairOutcome`. `register`: inspect the newest data object of the partition, run `SchemaCommitter`, then create the partition and emit `PartitionAvailable` with `origin=reconcile` listing the partition's objects. This is independent of receipts, so it repairs partitions whose receipts were already finalized. Dry-run unless `item.apply`. |
| `Explainer` | Explains, without writing anything, what crawlio would do with one object: resolution, contract, inspection, diff, decision. |
| `VersionPruner` | Plans removal of all table versions except the newest `keep` (minimum 2); `apply` exports each snapshot to the archive before deleting it. |
| `RollbackService` | `plan(table, change_id) -> RollbackPlan` and `apply(table, change_id, correlation_id) -> RollbackPlan`, for a table in the config. The plan lists the partitions registered or empty-candidate since the change; they stay untouched. It refuses a change that is not `applied`, is itself a rollback, has no previous snapshot, or is followed by an `applied` or `applying` change that has not been rolled back. `apply` first writes a rollback `ChangeRecord` (`applying`, an id derived from the table and change, the schema being rolled back, and that schema's snapshot) and only then restores the previous snapshot through `OwnedCatalog` with CAS. It publishes one `SchemaChanged` with `cause=rollback` and `origin=operator`, then marks the rollback record `applied` and the change `rolled_back`. A retry resumes from the rollback record: it skips a restore that already landed and re-delivers the same event id. A `CatalogConflict`, a vanished table, or a change that landed after the rollback record supersedes the record and asks for a new plan. |
| `SinkRouter` | `SinkRoute(sink, filter: SinkFilter(event_types, origins, modes))`. `publish(envelopes) -> PublishResult` sends each envelope to every matching route, attempts every route, and returns the union of failed ids. |

## 6. Entry points

- `handlers/ingest.py`:
  - Builds the services once per cold start from environment variables (`RuntimeSettings`).
  - Decodes every SQS record and runs one `handle_batch` over all object events.
  - Reports a record's `messageId` in `batchItemFailures` if any of its events is `retry`. If the batch raises, every record is reported.
- `handlers/reconcile.py`:
  - `list_tables`.
  - `plan_table({database, table, scope, apply})` writes the plan items as a JSON array to the archive and returns `{bucket, key, itemCount}`.
  - `apply_partition(item)` runs `PartitionRepair`.
  - Two state machines:
    - `ReconcileTable`: `plan_table`, then a Distributed Map over the plan file that runs `apply_partition`.
    - `ReconcileAll`: `list_tables`, then an inline Map that starts `ReconcileTable` executions synchronously.
- `cli.py`: argparse subcommands per interfaces §6. It uses the AWS adapters by default and the memory adapters for `explain --offline`.

## 7. Design review amendments

| # | Amendment |
|---|---|
| R1 | Batch ingestion with a table cache, memoised decisions, parallel inspection, batched partition writes and one publish per batch |
| R2 | `PublishResult` with per-envelope failures |
| R3 | Partitions copy the full table storage descriptor |
| R4 | `OwnedCatalog` guards every mutation |
| R5 | Envelope `origin` and `mode`, and sink filters |
| R6 | Plan/apply reconcile with scope window and Distributed Map |
| R7 | Partition counters removed until M2 |
| R8 | Token-fenced `Claim` with acquired/busy/finalized |
| R9 | Staged envelopes on receipts and `applying` change records, so retries replay the original events |
| R10 | Receipt-independent `PartitionRepair` |
| R11 | `ObjectKey` identity separate from `ObjectVersion` observation metadata |

Accepted with modification: lazy iterators and plan/apply work items instead of continuation tokens in port signatures.
