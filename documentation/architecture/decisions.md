# crawlio — Architecture Decision Record (v0.1)

Status: **ratified with amendments A1-A12**. Owner: crawlio maintainers.
Inputs: two independent design proposals, an external research review, two rounds of design review, and read-only evidence from a production data lake.

## 0. Product definition

crawlio is a **generic, serverless, config-driven catalog registrar** for Hive-partitioned S3 data lakes on the AWS Glue Data Catalog. It replaces discovery crawlers with:
event-driven, footer-only inspection -> policy-governed schema evolution -> idempotent partition registration -> typed domain events.
Nothing deployment-specific (table names, schedulers, account IDs, naming) lives in the core.

Engineering rule #1: **readability first**. Small cohesive classes, intention-revealing names, no comments, strict typing, no cleverness.

## 1. Decisions

| # | Topic | Decision |
|---|---|---|
| D1 | Table versions | `UpdateTable` always `SkipArchive=true` (opt-in `archiveVersions`). crawlio never writes table-level statistics/run ids, so routine ingest causes **zero** table writes. Every schema change stores the full previous `TableInput` (gzip; spilled to the archive S3 location with a pointer when > 300 KB compressed) enabling `crawlio rollback`. (A4) |
| D2 | Concurrency | No FIFO. Parallel inspection; idempotent `BatchCreatePartition` (AlreadyExists = success). Schema commits use Glue `VersionId` compare-and-set, reload-and-redecide on conflict. **Gate:** dev integration test proving Glue rejects stale `VersionId` on plain EXTERNAL tables. If it does not, production is **blocked** until a `CommitGuard` implementation demonstrably fences stale writers (lease expiry and in-flight requests). (A2) |
| D3 | Runtime/packaging | Python 3.14 Lambda, arm64, ZIP. CDK construct takes `lambda.Code` (zip or image). pyarrow behind a `FooterDecoder` port (pure-Python Thrift decoder may replace it later after golden tests). Size gate in CI. |
| D4 | State | DynamoDB `crawlio-state` (single-table: `TABLE#…/META`, `SCHEMA#hash`, `CHANGE#ts#id`, `PART#…/STATE`, `RUN#id`) + `crawlio-objects` (object receipts, TTL 45 d). No permanent per-object DynamoDB ledger. |
| D5 | Contracts | Versioned config document (JSON/YAML) validated by JSON Schema (`src/models`) and by pydantic at the Python boundary; stored as immutable S3 object or bundled file. Each deployment generates it in its own repository. |
| D6 | Evolution | Per-change-kind actions `apply / propose / quarantine / ignore`; presets `auto` (default), `additive`, `manual`, `strict`, guarded by reader safety (A8). Destructive kinds can never be `apply`. Top-level names lowercased; **nested field names preserved verbatim**; nested case-only mismatch = `field_case_mismatch` (default quarantine). CSV pinned by position; JSON by name with lenient string; Parquet by name. Bootstrap (create table from first file) opt-in. |
| D7 | Readiness | Events distinguish `PartitionAvailable` (registered + validated), `PartitionSettled` (heuristic quiet period, M2), `PartitionComplete` (marker/manifest strategy, later). Never claim completion heuristically. Partition timezone from config. |
| D8 | Record counts | Always `RecordCount(value, quality ∈ {exact, estimated, unknown})`. Parquet exact from footer. Text formats are exact only after parsing the whole object to EOF within compressed and decompressed budgets (`exactCountMaxBytes`, default 8 MiB); otherwise estimated (bounded head) or unknown. Counts carry their scope (object). (A1) |
| D9 | Inspection breadth | Every Parquet footer is read (tail range read, follow-up exact read if footer larger). Text formats read a bounded head. Reads outside the budget are a bug (tested). All range reads of one object are pinned to the first-seen ETag (`If-Match`); a generation change aborts the inspection and finalizes that generation's receipt as superseded, never mixing generations (A12.10). (A1, gate 8) |
| D10 | Legacy versions | `crawlio versions prune` (dry-run default, export to S3 first, keep ≥ 2 newest). |
| D11 | Removal/lifecycle | Handler accepts `ObjectRemoved:*` and `LifecycleExpiration:*`. `ObjectRemoved` only marks the partition `empty_candidate` when its prefix is empty; reconcile deletes it after the prefix stayed empty ≥ `removalGraceSeconds` (default 1800) to avoid racing delete-then-rewrite jobs. `LifecycleExpiration` removes immediately after the empty check. (A3) Deployment wiring: a separate bucket notification direct to the crawlio queue (verify in dev). Nightly reconcile is the correctness guarantee. |
| D12 | Cutover/safety | crawlio writes only tables carrying parameter `crawlio.owner=<deployment>`; per-table `mode: shadow | active` + optional target database override (shadow DB parity). IAM explicit Deny on `DeleteTable/BatchDeleteTable/DeleteDatabase`. Waves (A5): wait for the running legacy execution to finish -> apply and verify the exclusion -> claim the table (`crawlio.owner`) -> route the table's subscribers (for example a job scheduler) to crawlio events -> activate -> reconcile. A table with downstream subscribers cannot become `active` before its route exists, because crawlio intentionally creates no table versions (D1) that version-diffing consumers rely on. |
| D13 | Athena/EMR | Preserve existing partition indexes and SerDe/table parameters exactly; create the same index on tables crawlio creates; no partition projection on shared tables; never write table stats; stray non-`_`/`.` objects flagged as layout violations. File targeting = ledger lookup -> `"$path" IN (...)` + partition predicates (Athena) or direct-path reads (Spark). |
| D14 | File ledger | Queryable S3 Parquet ledger `crawlio_files` (one snapshot file per data partition, rewritten on settle), registered by crawlio itself; implemented as an `EventSink` (M2). |
| D15 | Notifications | **Seam only** (user directive). Use cases return typed `DomainEvent`s; `SinkRouter` fans out after commit to configured sinks (`log` v0.1, `eventbridge` v0.1 minimal, `ledger` M2). Until the M3 outbox, delivery is at-least-once via the receipt (A6): an object receipt is finalized only after every sink succeeds; any sink failure returns the SQS `batchItemFailure`, and the retry re-emits the same event id. `PartitionAvailable` is emitted per committed object batch (not only on partition creation) with a deterministic id. Durable outbox deferred (M3) without core changes. Schedulers stay deployment-side subscribers. |
| D16 | Catalog port | `Catalog` port with Glue adapter only. Iceberg/S3 Tables out of scope (tables would be `mode: external`). |

Rejected: four DynamoDB tables, AWS SDK for pandas layer, synthetic `aws.glue` events, reserved concurrency 10 (use ESM `MaximumConcurrency`), FIFO dispatcher, Fargate/EMR inspection, partition projection on shared tables.

## 2. Milestones

- **M1 (v0.1 core):** config + registry, inspectors (parquet/csv/json[.gz]), ports + in-memory adapters, AWS adapters (S3, Glue, DynamoDB, EventBridge), ingest + removal use cases, reconcile plan/apply, versions prune/rollback, Lambda handlers, CLI (`validate`, `explain`, `plan`, `reconcile`, `versions prune`, `rollback`), CDK `CrawlioState` + `Crawlio` constructs, JSON Schema + examples, docs.
- **M2:** settle sweep + `PartitionSettled`, ledger sink + `crawlio_files`, `crawlio files` targeting helper, Step Functions Distributed Map reconcile at PB scale.
- **M3:** durable outbox, per-file events, column statistics, symlink load views, pure-Python footer decoder.
- **Later (stakeholder request, 2026-10-29):** an operator frontend/dashboard: tables, schema change history and pending proposals, quarantines, partition and receipt status, reconcile runs, and event delivery health. It is built on a read model over the existing state and events. Until then, the runtime must keep that data queryable and must not add anything a dashboard would need to reverse-engineer.

## 3. Verification gates (dev account, before prod)

1. Stale `VersionId` rejected by `UpdateTable` on EXTERNAL tables (D2).
2. `LifecycleExpiration` notification coexists with existing bucket notifications (D11).
3. Athena `"$path" IN (...)` reduces `DataScannedInBytes`; Spark `_metadata.file_path` pruning on consumer EMR versions (D13).
4. pyarrow zip ≤ 230 MB unzipped on arm64 Python 3.14 (measured 149 MB raw before stripping).
5. Shadow no-op soak (A7): ≥ 14 days with zero `UpdateTable` and zero quarantines on unchanged tables; baseline import -> render matches Glue byte-for-byte for every prod table (nested camelCase included).
6. Legacy notification parity (A7): every legacy load notification during shadow has a matching crawlio `PartitionAvailable` for the same table and partition.
7. Engine compatibility (A7): Athena v3 and the consumers' EMR Spark/Hive versions read historical and newly evolved partitions correctly (CSV headers, nested camelCase, missing columns, approved widenings, and Parquet columns of null type against an existing typed column; A12.1 treats these as unsafe for every reader until this gate proves otherwise).
8. Generation safety (A1, A10): overwriting an unversioned object between footer range reads yields a superseded receipt or a rejection, never mixed metadata (A12.10). On a versioned source, an overwrite between reads still returns the original generation.
9. ETag and KMS observations (A10): record ETag behaviour for representative ApplyUpserts overwrites with Bucket Keys enabled, and the KMS permissions checksum retrieval needs. Observations only, not a uniqueness guarantee.
10. Service edge behaviour (A12.10 follow-up): `PutEvents` to a missing or deleted bus is reported as a failed entry, not silently accepted. A `HeadObject` on a deleted object returns 404 when the role holds prefix-scoped `s3:ListBucket`, and 403 when it does not. `glue:GetTables` on a non-exclusive database with table-scoped grants behaves as the runtime and interfaces §3 assume (marked VERIFY until this gate runs).

## 4. Ratification amendments

A1 text counts exact only after full parse; ETag-pinned reads. A2 no automatic lease fallback. A3 removal grace period. A4 compressed/spilled previous `TableInput`. A5 cutover sequence + subscriber routing. A6 receipt-gated at-least-once events. A7 gates 5-8.

### A8 Schema evolution defaults (2026-10-28, design ruling on stakeholder Q4)

Auto-apply is the default, guarded by reader safety.

1. **Presets:** `auto` (default), `additive`, `manual`, `strict`. `locked` is renamed to `strict`, with no alias because v0.1 is unreleased.

   | Change kind | auto | additive | manual | strict |
   |---|---|---|---|---|
   | columnAdded, fieldAdded | apply | apply | propose | quarantine |
   | typeWidened | apply if reader-safe, else propose | propose | propose | quarantine |
   | typeNarrowerInFile | ignore if reader-safe, else quarantine | same as auto | same as auto | same as auto |
   | columnMissing, fieldMissing | ignore | ignore | ignore | ignore |
   | typeConflict, positionMismatch, fieldCaseMismatch | quarantine | quarantine | quarantine | quarantine |

2. **Reader safety overrides presets and explicit `apply` overrides.**
   - **Readers config field:** a new field `compatibility.readers` lists the engines that read the table, e.g. `["athena-v3", "spark-3.5", "spark-4", "hive-3"]`. The default `["unknown"]` uses the conservative rule.
   - **Conservative rule:** only integer widenings within the 32-bit family (tinyint or smallint to smallint or int) are reader-safe.
   - **Known readers:** the matrix lives in one domain module, `ReaderCompatibility`. It covers Parquet versus text SerDes, and Spark 3.x vectorized versus Spark 4 (int to bigint, float to double and decimal scale increases are unsafe on Spark 3.x).
   - **Unverified entries:** cells marked VERIFY count as unsafe until gate 7 passes.
   - **Downgrades:** an apply downgraded to propose stores both the requested and the effective action. It emits `SchemaChangeProposed` with reason `readerUnsafe:<format>:<from>-><to>`.
   **Reader-safety matrix (v0.1).** The question is always "can every listed reader read a file whose value has type F through a table column of type T". It applies to `typeWidened` (old files, new table type) and `typeNarrowerInFile` (new file, existing table type). Safe only if safe for every listed reader. VERIFY counts as unsafe until gate 7 passes.

   | F → T | Parquet: athena-v3 | Parquet: spark-3.5 | Parquet: spark-4 | Parquet: hive-3 | csv / json (any known reader) |
   |---|---|---|---|---|---|
   | tinyint/smallint/int → wider tinyint/smallint/int | safe | safe | safe | safe | safe |
   | tinyint/smallint/int → bigint | safe | unsafe | safe | VERIFY | safe |
   | float → double | safe | unsafe | safe | VERIFY | safe |
   | decimal widening | VERIFY | unsafe | safe | VERIFY | safe |
   | varchar(n) → varchar(m > n) or string | safe | safe | safe | safe | safe |
   | char(n) → anything | unsafe | unsafe | unsafe | unsafe | unsafe |

   `readers: ["unknown"]` (default) is safe only for the first row, for every format. `unknown` cannot be combined with named readers.
3. **JSON inference:** a column or nested field seen only as null is left out of the observed schema, so it reads as missing (ignored) until a non-null value arrives; it is never added on null evidence.
4. **CSV:** added columns are accepted only when appended at the end, and the header's first k names must equal the table's first k columns.
   - Columns missing at the end are `columnMissing` (ignored); they read as NULL.
   - A column missing in the middle, inserted, reordered or renamed is `positionMismatch` (quarantined).
5. **`crawlio schema refresh CONFIG --table T (--from s3://key ... | --latest N) [--apply] [--readmit]`** is the operator path for `strict` and `manual` tables and the only way to approve `proposed` changes.
   - **Merge only:** it merges the chosen files' schemas into the current schema and never removes or reorders columns.
   - **Committer:** it applies through `SchemaCommitter`, which keeps ownership, CAS, reader safety, a `ChangeRecord` and rollback.
   - **`--latest N`:** reads from receipts, so it only covers the 45-day receipt TTL; older files need `--from`.
   - **`--readmit`:** replays quarantined receipts through ingest after the change, so their partitions get registered.
6. **Committer duties:**
   - Rebuild the OpenX JSON SerDe `paths` parameter whenever top-level columns change.
   - Rollback lists the partitions created after the rolled-back change, because they carry that change's StorageDescriptor.
7. **Documented limits:**
   - Quarantine cannot hide a file inside an already-registered partition, because engines read the whole prefix. `strict` protects the schema, not readers.
   - Rollback restores metadata, not the compatibility of data already written.
   - Gate 5's soak must run with the preset that will be used at activation.
   - Gate 7 can first run locally against Spark 3.5/4, Trino and Hive containers with fixture files. Athena stays a later, human-run check.

### A9 Fault tolerance (2026-10-30, design ruling)

1. **Crash windows, proven by tests.**
   - `FaultInjecting<Port>` decorators raise `SimulatedCrash` at named points (catalog write, state write, stage, publish, complete), including lost responses, partial batch failures, expired leases and rebatching.
   - Each case is replayed with fresh services. The test asserts:
     - the catalog converges;
     - receipts reach a final status;
     - every event id is published at least once with the same id;
     - there are no duplicate `CHANGE#` items;
     - fencing holds.
   - Any boundary that fails gets a fenced intent record written before the catalog mutation. Bootstrap, repair, removal, refresh and rollback are included. Recovery replays the intent, never fresh inference.
   - `_record_unless_present` becomes a conditional put.
   - Receipts that are pending, `publishing`, or hold an intent never expire by TTL.
2. **Retry classes and DLQ.**
   - A transient failure returns an item failure and sets visibility to min(60 s × 2^(n−1), 1 h) with equal jitter (half that cap plus a uniform random share of the other half, so a retry never comes back sooner than half the cap), where n is `ApproximateReceiveCount`. A `busy` claim waits out the lease.
   - Deterministic failures become `ObjectRejected` and are acknowledged. Receipts record `attempts` and `lastError`.
   - `maxReceiveCount` 10. Source queue and DLQ retention are 14 days each. Visibility ≥ 6 × the function timeout plus the batching window.
   - Runbook: alarm → `crawlio explain <key>` → fix → canary redrive → rate-limited `StartMessageMoveTask` → verify. Never erase receipts to force delivery.
3. **Missed objects.**
   - Reconcile `scope: recent` diffs listed objects against receipts over the lookback. Coverage checkpoints are persisted.
   - META gets `lastCommittedAt`. `TableStale` fires, with an alarm, when a table exceeds `expectedEveryMinutes`.
   - Beyond the lookback, the operator runs `--since`.
   - The Inventory-manifest backfill is M2; its port seam lands now. PB-scale recovery cannot be claimed until that backfill works. Inventory is never evidence for deletion.
4. **AWS clients.**
   - botocore `standard` mode, 6 attempts, connect timeout 2 s, read timeout 20 s, all capped by the remaining Lambda deadline.
   - Throttles, 5xx and SlowDown → `TransientError`. Batch APIs retry only the failed entries. CAS conflicts reload and redecide. Auth and config errors need an operator.
5. **Concurrency and Step Functions (TS).**
   - Defaults, all configurable: ingest ESM `maxConcurrency` 10, Distributed Map concurrency 5, ReconcileAll table concurrency 2, with an overlap guard (conditional put on `RUN#active`).
   - The Glue request budget is shared across all shards; per-shard concurrency does not cap TPS. Glue TPS quotas are VERIFY.
   - LambdaInvoke retries cover `Lambda.TooManyRequestsException` and `TransientError`: interval 2 s, ×2, 6 attempts, max delay 30 s, FULL jitter.
   - ReconcileAll catches failures per table.
   - Distributed Map tolerated failures default to 0% and are configurable. Expected quarantines are outcomes, not failures. ResultWriter is on; `SummarizeRun` writes counts to `RUN#` and alarms on any failure. Partial resume uses `RedriveExecution`.
6. **Sinks.**
   - The consumer contract is at-least-once, unordered delivery, deduplicated on `id`. EventBridge acceptance is not downstream delivery.
   - Rule targets that crawlio creates get a retry policy and a DLQ.
   - An alarm fires on the age of the oldest `publishing` receipt.
   - Operator delivery replay comes now; the outbox dispatcher is M3.
7. **DR (TS).**
   - Must survive:
     - `CHANGE#`, since it holds the approvals and rollback history;
     - the archive bucket, versioned;
     - immutable config revisions;
     - pending envelopes;
     - KMS access.
   - Rebuildable: META, `SCHEMA#`, `PART#`, receipts and `RUN#`.
   - The construct accepts existing table names so it can adopt PITR-restored tables.
   - Restore runs with writers paused, and restored intent is reconciled against the live catalog before replay. There is no active-active regional promise.

### A11 IAM scale, empty schema, tooling, dashboard seams (2026-10-30, design ruling)

1. **IAM (TS). This finalizes A10.5.**
   - Exact table ARNs by default; `exclusive: true` opts into `table/<db>/*`.
   - Policies are packed by serialized size, counting every attachment.
   - `managedPolicyQuota` prop, default 10.
   - On overflow, synth fails with guidance to split into disjoint deployments by database group. Each group gets its own construct, role, queue and config, plus an SNS subscription filtered on the key prefix.
   - Rejected: wildcard broadening, runtime role switching, tag conditions (Glue tables cannot be tagged), and inline policies (10,240 characters per role).
   - `GetTables` on non-exclusive databases is VERIFY.
2. **Empty observed schema.**
   - "Empty" means no typed columns are left after null-only columns and fields are dropped (A8). Never render `struct<>`, and never bootstrap or evolve from empty evidence.
   - Table exists: the decision is unchanged under every preset; register the partition and emit `PartitionAvailable`.
   - Table missing: `SchemaQuarantined` with `tableMissing`; PartitionRepair registers the partition once the table exists.
   - Record empty evidence explicitly. A parse failure is never reported as empty.
   - Header-only CSV checks names only. Zero-row Parquet is not empty.
3. **TS 6.0 and Vitest (TS). Deferred until offline v0.1 works end to end.**
   - TS 6 comes first, as its own change. ts-jest 29.4 accepts TS < 7, so it does not block the upgrade.
   - No `ignoreDeprecations`. Set `types` and `rootDir` explicitly, keep the NodeNext/ES2022/strict settings, and check ts-node, typescript-eslint and CDK compatibility.
   - Vitest follows separately. It does not remove bundling's ts-node dependency.
   - Gates for each step: the same test count and coverage, byte-identical synth templates and asset hash, and `check:bundle` green.
4. **Dashboard seams. No API or dashboard is deployed now.**
   - CLI `--json` output carries `schemaVersion` and accepts `since`, `until`, `limit` and an `after` cursor; it is the future API boundary.
   - Receipts go onto gsi1 at claim time.
   - Each reconcile writes a `RUN#` record with counts, coverage and the execution ARN.
   - Envelopes carry `schemaVersion`, `crawlioVersion`, `deployment` and `correlationId`. Operator actions carry `origin=operator` and `actor`.
   - Records keep requested/effective actions, reason codes, attempts and delivery state.
   - EMF metric names are stable, and the per-table dimension is opt-in.

### A10 Security review rulings (2026-10-30, design ruling with stakeholder answers)

Amends D3, D4, D9, D11, D12 and R11. Owners update `interfaces.md` §3–§5 in the same change.

1. **Authorization inputs are synth-time literals (D12).**
   - The config key, database names, table names and data prefixes must be resolved literals.
   - An unresolved token throws an error that names the property.
   - AWS pseudo-parameters (account, region, partition) are trusted inside ARNs.
   - Dev/test stack suffixes come from synth-time props or CDK context, never from a `CfnParameter`.
2. **Build integrity gate (D3), next to the size gate.**
   - `uv` is pinned by version and artifact hash, or comes from a uv image pinned by digest.
   - The builder image is pinned by digest.
   - `uv export` keeps hashes and installation uses `--require-hashes`; workspace source is copied separately.
   - The asset hash covers the lockfile, sources, bundling recipe text, uv version, image digest, architecture and Python version.
3. **Notification trust (D11).**
   - Every S3→SQS `SendMessage` Allow requires both the exact `aws:SourceArn` and `aws:SourceAccount`.
   - The account is `bucket.env.account` when resolved, otherwise the stack account; an explicit `ownerAccount` prop overrides both.
   - There is no parallel ARN-only Allow.
4. **Object generation (D4, D9, R11).**
   - Source versioning is not required.
   - Generation is `v:<versionId>` when S3 supplies a real version id, `s:<sha256>` in SHA-256 mode, and `e:<etag>` otherwise. A `"null"` version id is ignored.
   - The receipt key and event ids use the typed generation. Nothing is deployed, so there is no migration; the format freezes before the first deploy.
   - Every GET, range GET and HEAD is pinned to the same `VersionId` when one is present, and uses `If-Match` consistently when not. Ingest roles get a scoped `s3:GetObjectVersion`.
   - Unversioned sources keep ETag plus `If-Match` as the fence. This is an accepted limitation:
     - ETags, including SSE-KMS ETags, are not guaranteed per-write identifiers;
     - same-ETag rewrites may be deduplicated;
     - same-ETag replacement (ABA) cannot be fenced.
   - Threat model: writers to a configured prefix are trusted for content. Quarantine is a data-quality control, not a security boundary.
   - SHA-256 mode is an optional per-source `integrity: sha256`, off by default:
     - Inspection issues HeadObject with `ChecksumMode=ENABLED` before and after the range reads, and requires `ChecksumSHA256`. The generation keeps the `ChecksumType` and the `-N` suffix of composite multipart checksums.
     - A missing checksum causes `ObjectRejected`.
     - A checksum change between the two HEADs raises `ObjectGenerationChanged`. The inspection aborts and that generation's receipt is finalized as superseded (A12.10).
     - Reconcile issues a HEAD for each object it replays, so its generations match those built from notifications.
     - This is a metadata check, not full-object verification, and it does not make multi-range reads atomic.
     - CRC checksums are never a fence.
   - KMS reads use the existing per-key `kms:Decrypt` grant. `kms:GenerateDataKey` is not granted unless gate 9 shows it is required.
5. **Glue write scope (D12). Direction only; the final shape is set with the IAM 10-managed-policy decision.**
   - Writes use exact configured table ARNs by default.
   - `exclusive: true` on a database opts into `table/<db>/*`.
   - Policies are packed by serialized size. A wildcard is never broadened to fit, and exceeding a quota fails synth with guidance.
   - `OwnedCatalog` stays.
6. **Recovery defaults.**
   - Both DynamoDB tables have PITR and deletion protection on by default, and both are configurable through props.
   - Recovery across receipts, the catalog and delivered events is not atomic. A9 finalizes the procedure.
7. **Gates.**
   - Gate 8 adds: on a versioned source, an overwrite between reads still returns the original generation.
   - New gate 9 records observations, not a uniqueness guarantee: representative ApplyUpserts overwrites with Bucket Keys enabled, the ETag behaviour, and the KMS permissions that checksum retrieval needs.

### A12 Pre-release rulings (2026-12-09, design ruling)

1. **Format evidence.**
   - A Parquet column or nested field typed `null` is the bottom type.
     - It never adds a column or nested field.
     - A struct whose fields are all null-typed adds nothing.
     - Against an existing typed column it is `typeNarrowerInFile` and goes through the A8 reader check. Under `unknown` readers it is unsafe, so the file is quarantined. No new change kind is added.
   - A valid zero-column Parquet footer is empty evidence (A11.2). Typed zero-row Parquet is not empty. A corrupt footer stays a rejection.
2. **Config.**
   - `S3Prefix` relaxes to URI shape on both sides. The parity fixtures still reject exactly the same set, and bucket errors name the bucket.
   - Bucket names follow the current S3 rules only. Legacy names are rejected with an error that names the bucket.
   - The config JSON nesting limit of 64 is documented in interfaces §1, separately from the Hive type nesting limit of 100.
3. **Identity and events.**
   - The SHA-256 generation format is frozen as `s:sha256:<base64>[-N]`. Precedence stays `v:`, then `s:`, then `e:`.
   - `PartitionAvailable.detail.objects[]` carries an optional `versionId`, which is null when the source is unversioned. It is not part of the event id. Events carry no checksums.
   - `ObjectGenerationChanged` carries the expected typed generation. `NoSuchVersion` means the object was removed and is not retried.
   - Every event detail has a versioned JSON Schema in `src/models`, with EventBridge pattern examples and documented availability and deduplication semantics. Routing to schedulers belongs to the deployment.
4. **Application.**
   - OpenX `paths`: no new `Catalog` port method.
     - `StorageFormat.for_schema()` derives the SerDe parameters in the domain.
     - `update_schema` writes the columns and the derived SerDe parameters in the same version-fenced write and keeps everything else verbatim.
   - Stale `applying` change records are never retired by age or TTL.
     - A record becomes `superseded`, a new final status, only after a fresh read proves the update never landed: the catalog `VersionId` still equals the record's base and the catalog fingerprint differs from the record's target.
     - Otherwise the record is resumed and its events are replayed.
     - A `stuckChanges` metric counts records left `applying` for more than one hour.
   - Landing evidence: every crawlio table write stamps the change record id as the `crawlio.changeId` table parameter in the same version-fenced write. Resume, supersede and rollback decide whether a change landed by reading the stamp. The `VersionId` and fingerprint rule above applies only when the stamp is missing, because an external writer changed the table.
   - A change record keeps the provenance of its first emission, and replays reuse it, so sinks that filter by origin see the original origin.
   - Rollback:
     - takes the sink router, envelope factory and clock, and reuses the same delivery collaborator as ingest and repair;
     - stages its intent and finalizes after the sinks accept;
     - emits `origin=operator`, and reports affected partitions without rewriting them.
5. **Build.**
   - `BundlingToolchain` and its default are exported. A `bundlingToolchain` prop supports registry mirrors.
   - Synth rejects a builder image that is not pinned by `@sha256:` digest, or a toolchain without wheel hashes. The toolchain is part of the asset hash.
   - The mypy source and test targets live in the root `pyproject.toml`.
6. **Security findings SEC-006 and SEC-007.**
   - **SEC-006:** interfaces §3–§4 cover scoped version reads, exact and exclusive Glue scope, notification trust, and recovery defaults and opt-outs.
     - The A10.1 synth-time literal list extends to `ownerAccount` (a 12-digit literal), the source and archive buckets, the event bus ARN and KMS key ARNs. Pseudo-parameters stay allowed.
     - §3–§4 carry a fenced, machine-readable block that an IaC test compares with the synthesized template.
   - **SEC-007** is A9 hardening. Recovery runbook:
     1. Pause writers (event source mappings and schedules).
     2. Restore both tables to one timestamp.
     3. Run `crawlio reconcile --scope all --apply`.
     4. Compare META with the catalog.
     5. Republish `publishing` receipts; event ids are stable.
     6. Audit, then resume.
   - Turning off PITR or deletion protection requires an explicit `acknowledgeRecoveryLoss: true`.
7. **Deployment neutrality.**
   - Code, tests, fixtures and docs use neutral names and synthetic data. Fixtures keep a camelCase segment with a lowercase key, for example `arrivalYear={value}` mapping to `arrivalyear`.
   - A neutral adoption and cutover guide ships. Dependencies resolve from public registries only.
8. **Offline v0.1 is done when:**
   - **End-to-end:** an offline test runs through the real handlers on moto, Stubber and in-memory adapters, driven by notification fixtures. It covers:
     - bootstrap;
     - Parquet, CSV and JSON ingest;
     - automatic evolution;
     - quarantine, then `refresh --readmit`;
     - an overwrite;
     - the removal grace period;
     - mixed SQS batches;
     - a dropped notification recovered by reconcile;
     - rollback;
     - prune;
     - CLI dry-run and apply.
   - **Invariants:**
     - N ingests with no schema change create zero table versions;
     - event ids are unchanged after injected crashes;
     - receipts finalize;
     - no change record is duplicated;
     - stale writers are fenced.
   - **Reconcile:** proven by state machine template assertions plus a Python driver.
   - **Gates:**
     - format, lint and strict typing;
     - the coverage floor;
     - the TypeScript build and tests;
     - the parity tests;
     - offline synth;
     - Docker bundle integrity and size;
     - a green fault matrix;
     - `npm audit` and `pip-audit` with no high or critical advisories.
   - **Reviews:** an independent code review, and a security review with no finding of MEDIUM or higher left without a disposition.
   - **Release `0.1.0a1`:** the README states that gates 1–10 are not yet verified in AWS and makes no PB-scale claim. cdk-nag is deferred past v0.1.
9. **Public repository minimum:**
   - **License:** Apache-2.0, with a LICENSE file and a NOTICE file, and `Apache-2.0` in every package manifest.
   - **Project files:**
     - README (quickstart, limits, status);
     - SECURITY.md (private reporting by email to the maintainer until GitHub private vulnerability reporting is enabled);
     - CONTRIBUTING (how to run the gates);
     - CHANGELOG.
   - **Continuous integration:** GitHub Actions runs the offline gates from item 8 on pushes and pull requests.
     - Read-only token permissions by default.
     - Third-party actions pinned to a full commit SHA.
     - No `pull_request_target`.
     - No cloud credentials.
   - **Dependabot:** covers npm, pip/uv, GitHub Actions and Docker base images.
   - **Repository security settings:** secret scanning, push protection and private vulnerability reporting are a maintainer follow-up after the first push, not part of v0.1.
   - **Pre-publication scan:** a secret and internal-metadata scan of the exact published tree.
10. **Reconcile replay and generation changes:**
   - **Reconcile uses the ingest path.**
     - Each listed object without a final receipt goes through the same fenced ingest flow as a notification, with `origin=reconcile`: claim, inspect, commit, register, stage, finalize.
     - Reconcile never registers an object it has not inspected, and never writes a receipt for an object that was only listed or sampled.
     - A BUSY claim means another invocation owns the object, so reconcile skips it.
     - For versioned sources, reconcile HEADs each object so its generation matches the one a notification would carry.
   - **Lookback.**
     - The object-to-receipt comparison runs only inside the lookback window.
     - Validation enforces `lookbackHours` ≤ receipt TTL minus 1 day.
     - `scope: all` replays only partitions missing from the catalog.
     - Partition repair stays separate. It only fixes catalog drift for objects that already have final receipts, and emits no per-object events.
   - **Generation change mid-inspection.**
     - `ObjectGenerationChanged` aborts the inspection. The old generation's receipt is finalized as superseded: no catalog write, no event.
     - The new generation converges through its own notification or, if that notification is lost, through reconcile.
     - `NoSuchKey` and `NoSuchVersion` remain removals (item 3).
   - **End-to-end invariants.** These must hold whether the notification or reconcile arrives first, or both at once:
     - every object generation has exactly one final receipt;
     - an object appears in exactly one distinct `PartitionAvailable` id, which may be published more than once;
     - the second arrival is DUPLICATE with zero catalog writes;
     - the catalog ends identical in every order;
     - a staged replay after a sink failure finalizes the receipt.
   - **Overwrite fault tests.**
     - The catalog ends equal to processing only the newest generation.
     - An aborted inspection emits nothing. Every published event's evidence passed its generation fence (If-Match, plus the checksum for `s:`) before the catalog commit. S3 and Glue cannot be read at the same instant, so no stronger freshness is claimed.
     - Redelivering the old generation, or delivering it late, is DUPLICATE or superseded with zero catalog writes.
   - **Staged replay after an object change.** Suppose the catalog commit landed and envelopes were staged, but publish failed, and the object was then overwritten or deleted. The staged envelopes are replayed unchanged. Once the sinks accept them, the receipt is finalized with the staged intended receipt, not as superseded or removed. The catalog change really happened, and A9 replays intent rather than inferring afresh.
   - **Rewrites of a repeated generation (ABA).**
     - **Scope:** applies only to generations that can repeat, `e:` and `s:sha256:`. A `v:` generation never repeats, so it stays DUPLICATE.
     - **Receipt fields:** the receipt stores `sequencer` (from the notification, if it has one), `lastModified` (from the fenced read) and `writeOrdinal` (starting at 0). The sequencer is stored upper-case and left-padded with zeros to a fixed width, so comparing strings matches the S3 ordering rule. Sequencers are compared only within one object key.
     - **Notification path:** a final receipt of any status, COMMITTED included, is reopened only when the event's sequencer is greater than the stored one.
       - If the receipt has no stored sequencer, HEAD the object and reopen only when its `LastModified` is later than the stored value.
       - Otherwise the result is DUPLICATE, with zero S3 and Glue calls.
     - **Reconcile path:** reopen only when the listed `LastModified` is later than the stored value. A reconcile reopen clears the stored sequencer. A rewrite within the same second is caught only by the notification path, and this is a documented limit.
     - **Reopen:** uses the token-fenced conditional `reopen()` (never a delete) and increments `writeOrdinal`. The normal fenced flow follows: If-Match pins the reads, and `s:` also re-checks the checksum.
     - **Event ids:** an event id includes the receipt's `writeOrdinal` when it is above 0, so both paths derive the same id. Ordinal 0 leaves today's ids unchanged.
     - **Tests:**
       - A→B→A, and a delete followed by an identical rewrite, are inspected again, pass the A8 reader-safety check and emit a new id.
       - A stale redelivery is DUPLICATE with zero S3 and Glue calls.
       - A notification and a reconcile for the same rewrite, arriving in either order, produce one id.

## 5. Stakeholder answers and working assumptions

Recorded 2026-10-28. Rows marked **confirmed** came from the stakeholder; the rest are working assumptions that can change without redesign.

| # | Question | Working assumption |
|---|---|---|
| Q1 | How do schedulers learn about new loads? | **Confirmed 2026-10-30:** both paths during cutover. Existing triggers stay available, and the deployment routes `PartitionAvailable` from EventBridge to its scheduler using the published event-detail contract (A12.3). A5 still governs subscriber rerouting. |
| Q2 | Do producers write `_SUCCESS`/manifest markers? | No; each object is available on arrival. |
| Q3 | Publication boundary | Generic core is public-grade; deployment config stays private. |
| Q4 | Schema drift policy | **Confirmed:** auto-apply by default, with propose and strict options. Strict plus an on-demand refresh is the recommendation for tables that misbehave. The preset matrix is in A8. |
| Q5 | Phase-0 version prune | **Confirmed:** export each version to an S3 path the operator chooses, then delete. Retention on exports is optional and user-set (`versionExportRetention`); default keeps them forever. |
| Q6 | Other readers of crawler stats or old versions | None besides the deployment's scheduler integration. |
| Q7 | Consumer engine versions | Unknown, so type widening is treated as breaking (proposed, not applied). |
| Q8 | Iceberg within 12 months | No; Hive-style external tables only. |
| Q9 | Load identity | Filename pattern (`loadId` regex), with manifests as a later extension. |
| Q10 | Ledger freshness | Minutes. |
| Q11 | Two-step file targeting (ledger lookup, then `"$path"` filter) | Acceptable. |
| Q12 | Object keys | Write-once; an overwrite is handled as a new generation, not optimised. |
| Q13 | Verification gates in dev | **Confirmed:** no AWS testing or deployment of any kind at this stage. All tests are local (moto, Stubber, in-memory). Gates 1-9 run later, by a human. |
| Q14 | Lake Formation | **Confirmed 2026-10-30:** not supported in v0.1. Ownership stays IAM exact table ARNs plus `OwnedCatalog` (A11.1); LF-Tags are not planned. |
| Q15 | IAM managed policies per role | **Confirmed 2026-10-30:** keep the conservative `managedPolicyQuota` default of 10. |
| Q16 | Source versioning, cross-account, deploy-time parameters | **Confirmed 2026-10-30:** source buckets stay unversioned (A10.4); no cross-account sources; CloudFormation parameters for names or prefixes only in dev/test, which A10.1 serves through synth-time props or context. Shared databases with unowned tables: unknown, so exact table ARNs are the default. |
