# crawlio — Interface Contract (v0.1)

Binding contract between the Python runtime workstream (`src/code/lambda/crawlio`) and the TypeScript workstream (`src/models`, `src/iac`). Changes go through design review.

## 1. Configuration document (`crawlio.config.json`, version 1)

JSON, camelCase keys. JSON Schema lives in `src/models/schema/crawlio-config.schema.json` (draft 2020-12). Python validates the same document with pydantic models in `crawlio/config/`. Shared examples in `examples/` must pass both validators (cross-language contract test).

```json
{
  "version": 1,
  "deployment": "example-prod",
  "defaults": {
    "database": "example_lake",
    "mode": "active",
    "timezone": "America/Chicago",
    "partitionKeys": [
      { "name": "arrivalyear", "segment": "arrivalYear={value}", "pattern": "\\d{4}" },
      { "name": "arrivalmonth", "segment": "arrivalMonth={value}", "pattern": "\\d{2}" },
      { "name": "arrivalday", "segment": "arrivalDay={value}", "pattern": "\\d{2}" },
      { "name": "arrivalhour", "segment": "arrivalHour={value}", "pattern": "\\d{2}" }
    ],
    "partitionIndex": { "name": "crawler_partition_index" },
    "evolution": { "preset": "auto", "overrides": {}, "bootstrap": false },
    "compatibility": { "readers": ["unknown"] },
    "inspection": { "parquetTailBytes": 65536, "textHeadBytes": 65536, "exactCountMaxBytes": 8388608 },
    "removalGraceSeconds": 1800,
    "reconcile": { "lookbackHours": 72 }
  },
  "tables": [
    { "name": "inventory", "location": "s3://example-bucket/lake/inventory/", "format": { "type": "parquet" } },
    {
      "name": "rates",
      "location": "s3://example-bucket/lake/rates/",
      "format": { "type": "csv", "delimiter": ",", "headerLines": 1, "quoteChar": null, "compression": "none" },
      "columns": [ { "name": "comp_cd", "type": "string" }, { "name": "rate", "type": "double" } ]
    },
    {
      "name": "customers",
      "location": "s3://example-bucket/lake/customers/",
      "format": { "type": "json", "compression": "gzip" },
      "evolution": { "preset": "additive" },
      "exclude": ["**/*.tmp"]
    }
  ],
  "sinks": [ { "type": "log" }, { "type": "eventbridge", "busName": "crawlio-events", "filter": { "events": ["PartitionAvailable", "SchemaChanged", "SchemaQuarantined"], "origins": ["notification", "reconcile"], "modes": ["active"] } } ]
}
```

Rules:
- `tables` has at least one entry.
- `version` must be `1`. `deployment` matches `^[a-z0-9][a-z0-9-]{1,62}$`; it is written to table parameter `crawlio.owner`.
- Table fields override `defaults` field-by-field (`database`, `mode`, `timezone`, `partitionKeys`, `partitionIndex`, `evolution`, `inspection`, `removalGraceSeconds`, `reconcile`, `integrity`). `exclude` globs are relative to `location`.
- `name`: `^[a-z0-9_]{1,255}$`. `location`: `s3://<bucket>/<prefix>/`, a URI shape (`^s3://[^/]+/([^/]+/)*$`) with a non-empty bucket, zero or more non-empty prefix segments and a required trailing slash. A location outside that shape is reported as a pattern error. For a location in that shape the bucket is then checked against Crawlio's pinned bucket rule, which follows the S3 general-purpose bucket naming rules and adds the restriction that a dot must not be next to a hyphen: 3–63 chars of `a-z0-9.-`, starts and ends with a letter or digit, no `..`, no dot next to a hyphen (`.-`, `-.`), not IPv4-shaped, no reserved prefixes `xn--` `sthree-` `amzn-s3-demo-` or suffixes `-s3alias` `--ol-s3` `.mrap` `--x-s3` `--table-s3`; legacy bucket names with uppercase letters or underscores are rejected. Names in the S3 account-regional namespace (ending in `-an`) are accepted like any other name; their account and Region shape is not checked. Every bucket error names the bucket. Locations of two tables must not overlap (prefix of another). A table whose bucket is invalid takes part in no overlap check.
- The config document must not nest JSON values 64 or more levels below the root (root = level 0): a value at level 64 or deeper is rejected and level 63 is accepted. This limit is separate from the Hive type nesting limit of 100 in `columns[].type`.
- `mode`: `active` | `shadow`; `shadow` requires a `database` override different from `defaults.database`.
- `integrity`: `etag` (default) | `sha256` per decisions A10 item 4 (SHA-256 mode = HeadObject checksum fence; off by default).
- Explicit `null` is only valid where a field's type allows it (`format.quoteChar`); everywhere else `null` is a validation error, not "omitted".
- `sinks` omitted → `[{ "type": "log" }]`; `sinks: []` → no sinks (explicit opt-out).
- `partitionKeys[].segment` contains `{value}` exactly once; `pattern` is an optional regex for the value (see Partition patterns).
- Partition patterns: `pattern` is accepted only if it is in a small portable regex grammar and also compiles natively, so the Python and TypeScript validators reach the same verdict on every pattern. Grammar: alternatives separated by `|` (empty alternatives allowed), each a sequence of terms. A term is an assertion (`^`, `$`, `\b`, `\B`, `(?=…)`, `(?!…)`), which is never quantified, or an atom with an optional quantifier. An atom is a literal (any code point except the metacharacters `\ ^ $ . | ? * + ( ) [ ] { }` and surrogates), `.`, an escape, a class, or a group `(…)` / `(?:…)`. Escapes: `\d \D \w \W \s \S`, `\t \n \r`, `\xHH`, `\uHHHH` (not D800–DFFF), and a backslash before one of the metacharacters above (`\-` only inside a class). Classes `[…]` / `[^…]` are non-empty; members are literals, escapes and ranges `a-z` between two single characters (low ≤ high; a class escape never bounds a range); `^` is unescaped only as the first character, a literal `-` must be written `\-`, an unescaped `[` is rejected, and doubled unescaped `&&`, `||` or `~~` are rejected. Quantifiers: `*`, `+`, `?`, `{n}`, `{n,}`, `{n,m}` with n and m of 1 to 4 digits, at most 1000, n ≤ m, each followed by at most one lazy `?`; a quantifier must follow an atom (not the start, `|`, a group opener, an assertion or another quantifier). Group openers are only `(`, `(?:`, `(?=`, `(?!`, nested at most 32 levels. Rejected: backreferences (`\1`, `\k`), `\A \Z \z`, `\p \P`, `\u{…}`, `\x{…}`, every other escape, inline or scoped flags, named, atomic and conditional groups, comments, lookbehind, possessive quantifiers, lone `{`, `}` and `]`, unbalanced parentheses and brackets, and surrogates (literal or `\uD800`–`\uDFFF`). A violation names the construct and its 0-based code point position. After the grammar accepts, the native compile still runs (Python `re.compile` with `re.ASCII`; JavaScript `RegExp` with the `u` flag), and an accepted pattern compiles in both without error or warning. The verdict agreement is pinned by the differential corpus `shared-fixtures/partition-patterns/corpus.json`.
- `format.type`: `parquet` | `csv` | `json`. csv: `delimiter` (1 char, default `,`), `headerLines` (0..1, default 1), `quoteChar` (1 char or null), `compression` `none|gzip`; **`columns` required for csv**. json: `compression` `none|gzip`. parquet: no options.
- `columns[]`: `{ name, type }` where `type` is a Hive type string (primitives, `decimal(p,s)`, `char(n)`, `varchar(n)`, `array<>`, `map<,>`, `struct<>`; nesting depth at most 100); optional baseline for parquet/json.
- `evolution.preset`: `auto` (default) | `additive` | `manual` | `strict` (matrix in decisions A8). `compatibility.readers`: non-empty unique list of `unknown|athena-v3|spark-3.5|spark-4|hive-3` (default `["unknown"]`, conservative); table overrides defaults. Reader safety can downgrade `apply` to `propose`. `overrides` keys (camelCase change kinds): `columnAdded, fieldAdded, typeWidened, typeNarrowerInFile, typeConflict, positionMismatch, columnMissing, fieldMissing, fieldCaseMismatch`; values `apply|propose|quarantine|ignore`. `apply` only allowed for `columnAdded, fieldAdded, typeWidened`.
- Presets: see the matrix in decisions A8. `locked` no longer exists (renamed `strict`).
- `removalGraceSeconds`: integer 0..2592000 (30 days), default 1800. `reconcile.lookbackHours`: integer 1..1056 (receipt TTL of 45 days minus 1 day, decisions A12 item 10), default 72.
- `timezone`: an IANA zone or link name, matched case-sensitively; `Factory` and other non-geographic placeholders are rejected.
- Case folding: lowercasing of names (column-name collisions and key lowercasing) uses each runtime's Unicode database. Python 3.14 uses Unicode 16.0 and Node 24 uses Unicode 17.0, so the TypeScript validator can treat a few names using characters added in Unicode 17 (for example U+A7CE) as colliding where Python does not. The TypeScript validator is never laxer than Python, and a guard test on each side, reading `shared-fixtures/unicode-version.json`, fails if Python's Unicode version overtakes Node's.
- `sinks[].type`: `log` | `eventbridge` (`busName` required). Optional `filter` on every sink: `events` (event type names), `origins` (`notification|reconcile|operator`), `modes` (`active|shadow`); each omitted list means "all". Unknown sink types are a validation error.
- `reconcile` (optional, defaults/table level): `{ "lookbackHours": 72 }` — nightly reconcile scope.

## 2. Lambda entry points and environment

| Function | Handler | Trigger | Output |
|---|---|---|---|
| ingest | `crawlio.handlers.ingest.handler` | SQS (S3 notifications direct, via SNS, or via EventBridge->SQS) with `ReportBatchItemFailures` | `{ "batchItemFailures": [{ "itemIdentifier": messageId }] }` |
| reconcile-list | `crawlio.handlers.reconcile.list_tables` | `ReconcileAll` state machine task, input `{ "apply": bool, "scope": "recent" \| "all" }` | `{ "tables": [{ "database", "table", "apply", "scope" }] }` |
| reconcile-plan | `crawlio.handlers.reconcile.plan_table` | `ReconcileTable` state machine task, input `{ "database", "table", "apply", "scope" }` | `{ "bucket", "key", "itemCount" }` — plan file (JSON array of items) under the archive prefix `reconcile/` |
| reconcile-apply | `crawlio.handlers.reconcile.apply_partition` | `ReconcileTable` Distributed Map item `{ "database", "table", "values": [..], "action": "register|mark_empty|remove|report_violation", "location", "apply" }` | `{ "action", "outcome", "dryRun" }` |
| reconcile-summarize | `crawlio.handlers.reconcile.summarize_run` | `ReconcileTable` state machine task (`SummarizeRun` after the map, `SummarizeFailedRun` after a caught map failure), input `{ "database", "table", "apply", "scope", "executionArn", "startedAt", "result" }`; the run identity comes from the execution input, `startedAt` is the ISO-8601 start time of the ReconcileTable execution (`$$.Execution.StartTime`), `result` is the map output or the caught error | a summary that includes the number of failed plan items as `failed` |

State machines: `ReconcileTable` (plan_table → Distributed Map over the plan file → apply_partition, bounded concurrency, results written to the archive `reconcile/results/` prefix → summarize_run → fails the execution when `$.failed > 0`; a failure of the map is caught, summarized and then fails the execution) and `ReconcileAll` (list_tables → inline Map → `ReconcileTable` via `startExecution.sync`, where a failed table is caught within its own iteration so the remaining tables still run), the latter on the reconcile schedule with input `{ "apply": true, "scope": "recent" }`. Every Lambda task retries `Lambda.TooManyRequestsException` and `TransientError` with jittered exponential backoff (2 s, rate 2, 6 attempts, at most 30 s) and never retries `States.ALL`. CDK also adds a retry for the Lambda service exceptions (`Lambda.ClientExecutionTimeoutException`, `Lambda.ServiceException`, `Lambda.AWSLambdaException` and `Lambda.SdkClientException`) at 2 s, rate 2, 6 attempts, with no maximum delay and no jitter. The schedule target retries a failed delivery 3 times within 1 hour and then dead-letters to its own SQS queue.

Fault tolerance (A9): the ingest queue and its dead-letter queue keep messages for 14 days, a message moves to the dead-letter queue after 10 receives, and the visibility timeout is at least 6 times the ingest timeout plus the batching window. `maximumConcurrency` limits the ingest event source only. The reconcile fan-out is tuned by `reconcileItemConcurrency` (default 5, 1 to 10000), `reconcileTableConcurrency` (default 2, 1 to 40) and `reconcileToleratedFailurePercentage` (default 0, 0 to 100).

Environment variables (all functions):
- `CRAWLIO_CONFIG_URI` — `s3://bucket/key.json` or a file path in the bundle (required)
- `CRAWLIO_STATE_TABLE`, `CRAWLIO_OBJECTS_TABLE` (required)
- `CRAWLIO_ARCHIVE_URI` — `s3://bucket/prefix/` for spilled previous `TableInput`s and version-prune exports (required)
- `CRAWLIO_DRY_RUN` — `true|false` (default `false`)
- `CRAWLIO_LOG_LEVEL` — default `INFO`

Runtime: Python 3.14, arm64. Logs are single-line JSON (stdlib `logging` + crawlio JSON formatter).

## 3. IAM required by the runtime

- Glue: `GetDatabase, GetTable, GetTables, CreateTable, UpdateTable, GetPartitions, BatchGetPartition, BatchCreatePartition, BatchDeletePartition, CreatePartitionIndex`, on the catalog and the configured databases. Read actions cover each configured database and its tables. Write actions (`CreateTable, UpdateTable, BatchCreatePartition, BatchDeletePartition, CreatePartitionIndex`) use the exact ARNs of the tables crawlio owns (A10.5, A11.1). A database declared `exclusive: true`, meaning only crawlio writes to it, opts into `table/<db>/*` instead.
  - Policies are packed by serialized size, counting every attachment, within the `managedPolicyQuota` (default 10 managed policies per role). A wildcard is never broadened to fit. On overflow synth fails with guidance to split into disjoint deployments by database group, each with its own construct, role, queue and config, plus an SNS subscription filtered on the key prefix.
  - VERIFY: the `GetTables` scope on non-exclusive databases.
- Explicit **Deny**: `glue:DeleteTable, glue:BatchDeleteTable, glue:DeleteDatabase`.
- S3: `GetObject` on the config object; `GetObject`/`PutObject` on the archive prefix; `ListBucket` on each source bucket, conditioned on `s3:prefix` being each configured data prefix `p` or `p*` (the roles that HEAD/GET source objects, ingest and `apply_partition`, and `plan_table`), intended to let a missing object answer 404 instead of 403 (AWS finding F5; see VERIFY below), never unconditional; `GetObject` and `GetObjectVersion` on the watched data prefixes (below).
  - VERIFY (gate 9, AWS): S3 populates `s3:prefix` only on list requests, so it is unconfirmed whether a prefix-conditioned `ListBucket` turns the 403 for a missing object into a 404 on HEAD and GET. If it does not, the runtime must treat a 403 on a watched key like a missing object, and only after a conditioned `ListObjectsV2` check.
  - Reads of data objects are version-pinned (SEC-004, A10.4): every GET, range GET and HEAD carries the same `VersionId` when one is present. The ingest and `apply_partition` roles therefore get `s3:GetObjectVersion` next to `s3:GetObject`, scoped to the watched data prefixes only.
  - With a supplied data key, KMS is `kms:Decrypt` only. `kms:GenerateDataKey` is never granted, so the archive bucket must not use a customer-managed KMS key. SSE-S3 (S3-managed encryption) and the AWS-managed `aws/s3` key both work, because the `aws/s3` key policy grants use through S3 to in-account principals without an IAM grant. An archive bucket with a customer encryption key fails construction.
- S3→SQS notification trust (A10.3): every `SendMessage` Allow on the ingest queue carries both `ArnEquals aws:SourceArn` (the bucket ARN) and `StringEquals aws:SourceAccount`. There is exactly one owner account per bucket. It defaults to the account of the bucket when that is resolved, otherwise to the stack account, and the `ownerAccount` option of `receiveFrom` sets it explicitly. There is no ARN-only Allow.
- SQS: the ingest function consumes the ingest queue through its event source mapping, so its role has `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:ChangeMessageVisibility`, `sqs:GetQueueAttributes` and `sqs:GetQueueUrl` on the ingest queue only.
- DynamoDB: item read/write on both tables and the state GSI, without `DeleteItem` (items are never deleted: `reopen` is a conditional update and receipts expire by TTL). The item actions are `GetItem`, `PutItem`, `UpdateItem` and `Query`. The batch and transactional actions `BatchGetItem`, `BatchWriteItem` and `ConditionCheckItem` are never granted, because the runtime calls none of them. Each role gets only its part:
  - `ingest` and `apply_partition`: all four item actions, on both tables and the state GSI, and nothing on the objects table indexes.
  - `plan_table`: `GetItem` only, on the state table ARN only, with no index ARN.
  - `summarize_run`: `PutItem` only, on the state table only.
  - `list_tables`: none.
  - `Query` on the objects table `gsi1` is granted to no role: readmission and schema refresh run only from the CLI in v0.1.
- EventBridge: `PutEvents` on configured buses.
- Step Functions: `ReconcileAll` may `states:StartExecution`/`DescribeExecution`/`StopExecution` on `ReconcileTable`; `ReconcileTable` reads the plan file via Distributed Map `ItemReader` (`s3:GetObject` on the archive `reconcile/` prefix) and may `states:RedriveExecution` on the executions of its own state machine.
  - `ReconcileTable` also has `lambda:InvokeFunction` on `plan_table`, `apply_partition` and `summarize_run`, and `states:StartExecution`/`DescribeExecution`/`StopExecution` on its own executions, which are the child workflow runs of the Distributed Map (next to `RedriveExecution`).
  - `ReconcileAll` also has `lambda:InvokeFunction` on `list_tables`, and `events:PutTargets`/`PutRule`/`DescribeRule` on the CDK-managed rule that the `.sync` integration (`RUN_JOB`) uses to observe when `ReconcileTable` completes.
- Reconcile results (A9, A12): `ReconcileTable` writes the Distributed Map results through `ResultWriter` under the archive `reconcile/results/` prefix, and holds `s3:PutObject` (with the multipart actions) on that prefix only. The summarize function (`crawlio.handlers.reconcile.summarize_run`) reads those results with `s3:GetObject` on that prefix and writes the `RUN#` record with `dynamodb:PutItem` only, on the state table only. It gets no Glue allow, no data read and nothing on the objects table. It gets no `s3:ListBucket`, so a missing results file answers 403 AccessDenied rather than 404. That maps to `OperatorActionRequired`, is not retried, and the run fails loudly.
- Not granted to Lambdas (CLI/operator only): `GetTableVersions, BatchDeleteTableVersion, DeleteTableVersion` (Glue) and `dynamodb:DeleteItem`. Also never granted: `dynamodb:BatchGetItem`, `dynamodb:BatchWriteItem` and `dynamodb:ConditionCheckItem`, which no runtime code path calls.
- Authorization inputs must be known at synth time (A10.1, A12.6). These values end up in policy resources and conditions, so each one is resolved when the app synthesizes:
  - the config key, database names, table names, data prefixes and `archivePrefix`;
  - `ownerAccount`, a 12-digit literal;
  - the source buckets: the config bucket, the data location buckets and the `receiveFrom` buckets;
  - the archive bucket;
  - event bus ARNs and KMS key ARNs.

  Accepted values are literals, pseudo-parameters (partition, region, account, URL suffix) and resources defined in the same stack. Rejected are `CfnParameter`s, imports from other stacks and dynamic references; synth fails and names the property. Per-stage values come from props or CDK context.

This block is the machine-readable summary of this section; the IaC test `src/iac/test/InterfacesContract.test.ts` compares it with the synthesized example template.

```json crawlio-iam
{
    "deny": [
        "glue:BatchDeleteTable",
        "glue:DeleteDatabase",
        "glue:DeleteTable"
    ],
    "neverGranted": [
        "dynamodb:BatchGetItem",
        "dynamodb:BatchWriteItem",
        "dynamodb:ConditionCheckItem",
        "dynamodb:DeleteItem",
        "glue:BatchDeleteTableVersion",
        "glue:DeleteTableVersion",
        "glue:GetTableVersions",
        "kms:GenerateDataKey"
    ],
    "functions": {
        "crawlio.handlers.ingest.handler": {
            "allow": [
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:Query",
                "dynamodb:UpdateItem",
                "events:PutEvents",
                "glue:BatchCreatePartition",
                "glue:BatchDeletePartition",
                "glue:BatchGetPartition",
                "glue:CreatePartitionIndex",
                "glue:CreateTable",
                "glue:GetDatabase",
                "glue:GetPartitions",
                "glue:GetTable",
                "glue:GetTables",
                "glue:UpdateTable",
                "s3:GetObject",
                "s3:GetObjectVersion",
                "s3:ListBucket",
                "s3:PutObject",
                "sqs:ChangeMessageVisibility",
                "sqs:DeleteMessage",
                "sqs:GetQueueAttributes",
                "sqs:GetQueueUrl",
                "sqs:ReceiveMessage"
            ]
        },
        "crawlio.handlers.reconcile.apply_partition": {
            "allow": [
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:Query",
                "dynamodb:UpdateItem",
                "events:PutEvents",
                "glue:BatchCreatePartition",
                "glue:BatchDeletePartition",
                "glue:BatchGetPartition",
                "glue:CreatePartitionIndex",
                "glue:CreateTable",
                "glue:GetDatabase",
                "glue:GetPartitions",
                "glue:GetTable",
                "glue:GetTables",
                "glue:UpdateTable",
                "s3:GetObject",
                "s3:GetObjectVersion",
                "s3:ListBucket",
                "s3:PutObject"
            ]
        },
        "crawlio.handlers.reconcile.list_tables": {
            "allow": [
                "s3:GetObject"
            ]
        },
        "crawlio.handlers.reconcile.plan_table": {
            "allow": [
                "dynamodb:GetItem",
                "glue:BatchGetPartition",
                "glue:GetDatabase",
                "glue:GetPartitions",
                "glue:GetTable",
                "glue:GetTables",
                "s3:GetObject",
                "s3:ListBucket",
                "s3:PutObject"
            ]
        },
        "crawlio.handlers.reconcile.summarize_run": {
            "allow": [
                "dynamodb:PutItem",
                "s3:GetObject"
            ]
        }
    },
    "stateMachines": {
        "ReconcileAll": {
            "allow": [
                "events:DescribeRule",
                "events:PutRule",
                "events:PutTargets",
                "lambda:InvokeFunction",
                "states:DescribeExecution",
                "states:StartExecution",
                "states:StopExecution"
            ]
        },
        "ReconcileTable": {
            "allow": [
                "lambda:InvokeFunction",
                "s3:AbortMultipartUpload",
                "s3:GetObject",
                "s3:ListMultipartUploadParts",
                "s3:PutObject",
                "states:DescribeExecution",
                "states:RedriveExecution",
                "states:StartExecution",
                "states:StopExecution"
            ]
        }
    },
    "notificationTrust": {
        "action": "sqs:SendMessage",
        "conditions": [
            "ArnEquals:aws:SourceArn",
            "StringEquals:aws:SourceAccount"
        ]
    }
}
```

## 4. DynamoDB

Both tables: `pk` (S) partition key, `sk` (S) sort key, on-demand billing, SSE, point-in-time recovery (PITR) and deletion protection, both on by default.
- Disabling either protection requires `acknowledgeRecoveryLoss: true` on `CrawlioState` (SEC-007).
- `removalPolicy` accepts `RETAIN` (default) or `DESTROY`. `DESTROY` needs deletion protection off, and therefore the acknowledgement.
- `CrawlioState` can adopt existing tables by name through `existingTables`, for example PITR-restored tables (A9.7). It then creates no tables, and `pointInTimeRecovery`, `deletionProtection` and `acknowledgeRecoveryLoss` are rejected: a restore carries over neither TTL, PITR nor deletion protection, so re-enable them on the restored tables.
- The recovery runbook is the "Recovery" section of `src/iac/README.md`.

`crawlio-state` (sparse GSI `gsi1`: `gsi1pk` (S), `gsi1sk` (S)):
| Item | pk | sk | Key attributes |
|---|---|---|---|
| Table meta | `TABLE#<db>.<table>` | `META` | `fingerprint`, `glueVersionId`, `updatedAt` |
| Schema | `TABLE#<db>.<table>` | `SCHEMA#<fingerprint>` | `columns` (list of `{name,type}`), `firstSeenAt`, `firstSeenObject` |
| Change | `TABLE#<db>.<table>` | `CHANGE#<iso-ts>#<id>` | `status` (`applying|proposed|quarantined|applied|approved|rejected|rolled_back|superseded`; `superseded` is final and is set only after a fresh read proves the update never landed: the catalog `VersionId` still equals `baseVersionId` and the catalog fingerprint differs from `targetFingerprint`, A12.4), `changes` (list of resolved changes; each carries `kind`, `path`, `catalogType`, `observedType`, `requested`, `effective`, `reason`), `observedFingerprint`, `baseVersionId` (optional; the catalog table `VersionId` the change was computed against; absent for a bootstrap record) and `targetFingerprint` (optional; fingerprint of the merged table schema the update writes; absent when unknown), `provenance` (optional map `{mode, origin, correlationId}` of the change's first emission, using the `TableMode` and `EventOrigin` values; absent when unknown), `baseChangeId` (optional; the `crawlio.changeId` stamp of the table the change was decided on; absent when the base had no stamp or there was no table) and `baseFingerprint` (optional; schema fingerprint of that base table; absent for a bootstrap record), `sampleObject`, `previousTableInput` (gzip JSON, Binary) or `previousTableInputUri` (S3 pointer when > 300 KB compressed), `gsi1pk=STATUS#<status>`, `gsi1sk=<iso-ts>`. `add_change` and `record_change` write the change and its guard in one TransactWriteItems with no read; `add_change` conditions both on `attribute_not_exists(pk)` and returns false when either already exists (a legacy guard without `createdAt` included), so (table, change id) is unique regardless of createdAt; `record_change` puts the change unconditionally and conditions the guard on `attribute_not_exists(pk) OR createdAt = :c`, so a changed creation instant, or a legacy guard without `createdAt`, cancels the transaction on the guard's failed condition and raises `StateError` naming the change |
| Change id guard | `TABLE#<db>.<table>` | `CHANGEID#<id>` | `changeId`, `createdAt` (UTC text, the same instant the change's `CHANGE#` sort key is built from) |
| Partition | `PART#<db>.<table>` | `<values joined by '/'>` | `partitionKeys` (list of key names), `status` (`registered|quarantined|empty_candidate|removed`), `emptySince` (ISO, only for `empty_candidate`), `location`, `updatedAt` |
| Run | `RUN#<id>` | `SUMMARY` | `kind` (`reconcile`), `table` (qualified `<db>.<table>`), `startedAt`, `finishedAt` (fixed-width UTC ISO), `summary` (map: `scope`, `applied` (bool), `status`, `succeeded`, `failed`, `outcomes` (map of outcome name to count, `{}` when empty), `error` and `cause` only when present); written by one unconditional PutItem and read by one consistent GetItem |

`crawlio-objects` (TTL attribute `expiresAt`, 45 days, which bounds `reconcile.lookbackHours` at 44 days; sparse GSI `gsi1` on final and reopened receipts, projection ALL: `gsi1pk = TABLE#<db>.<table>#<status>` with the lowercase `ReceiptStatus` value (e.g. `TABLE#example_db.inventory#quarantined`), `gsi1sk = <updatedAt iso>#<sha256 hex of key>`, used by `schema refresh --latest` and `--readmit`; a reopened receipt keeps `table` and `gsi1sk` and moves to `gsi1pk = TABLE#<db>.<table>#reopened`, which lists the claimed object versions of the table whose quarantine was reopened, until a later completion replaces `table`, `gsi1pk` and `gsi1sk` (a completion without a table removes all three)):
| Item | pk | sk | Key attributes |
|---|---|---|---|
| Object receipt | `OBJ#<sha256(bucket/key)>` | typed generation: `v:<versionId>` when S3 supplies a real version id (a `"null"` id is ignored), `s:sha256:<ChecksumSHA256 text verbatim, including a composite -N suffix>` in SHA-256 mode (frozen format, A12.3), otherwise `e:<etag>` (quotes stripped) | `bucket`, `key`, `size`, `etag`, `versionId` (only with a real version id), `checksumSha256` and `checksumType` (`FULL_OBJECT|COMPOSITE`; only when the object carries a SHA-256 checksum), `status` (`processing|publishing|committed|quarantined|rejected|ignored|superseded|removed`; `superseded` (the generation changed mid-inspection) and `removed` (NoSuchKey/NoSuchVersion) are final), `updatedAt`, `sequencer` and `lastModified` (the sequencer text and the last modified of the observed version, the latter in epoch seconds with six decimals, each only when known; replaced by every claim and completion), `writeSequencer` (the sequencer of the write the receipt records, 32 upper case hex digits) and `writeLastModified` (epoch seconds with six decimals), together the evidence mark of the newest write seen: completion and `reopen_rewritten` record the stored mark merged with the evidence through the domain, so the mark is raised and never lowered, a mark without a sequencer never gains one, and each attribute is set or removed to match the merged mark, `writeOrdinal` (whole number, absent means 0; only `reopen_rewritten` raises it and completion never writes it), `token`, `leaseUntil`, `claimedObject` (map: `bucket`, `key`, `size`, `etag`, and `sequencer`, `lastModified`, `versionId`, `checksumSha256`, `checksumType` when present; the typed version of the latest acquired claim, written by every claim, left untouched by completion and reopen, and given the sequencer and last modified of the evidence by `reopen_rewritten`), `pendingEnvelopes` (gzip JSON, only while `publishing`), `intendedReceipt` (map, only while `publishing` and staged with an intended receipt: `status`, `object` (a map like `claimedObject`), the outcome attributes below, `writeSequencer` and `writeLastModified` when present, `writeOrdinal` when above 0, and `completedAt` (ISO) when present), `table`, `partition` (values joined by `/`), `partitionTable` (qualified table name of the partition; written with `partition`), `partitionKeys` (list of key names), `fingerprint`, `recordCount`, `recordCountQuality` |

Receipt claim = one conditional UpdateItem with a fresh `token` (`attribute_not_exists(pk) OR (status IN (processing, publishing) AND leaseUntil < now)`); a live lease means `busy`, a final status means `finalized`. The update asks for the new item and, when its condition fails, for the old one (`ReturnValuesOnConditionCheckFailure=ALL_OLD`), so a claim never re-reads: a finalized claim carries the stored receipt (completed at its `updatedAt`, with its write evidence and `writeOrdinal`) and an acquired claim carries the stored `writeOrdinal`. `stage` and `release` are one update conditional on `token` and on the receipt's typed generation matching the claimed object version (otherwise `ReceiptFenced`). `complete` is a consistent read of the write evidence mark followed by one update with the same fence, which also conditions on the mark that was read (an absent attribute must still be absent), so a write that moved the mark in between fails the fence; a refused completion leaves the mark untouched. Before publishing, the object's envelopes are staged (`status = publishing`); a receipt moves to a final status only after every staged envelope was accepted by every matching sink. Otherwise the SQS message is reported in `batchItemFailures`; the retry reclaims the receipt and republishes the staged envelopes (at-least-once, same event `id`). `expiresAt` is set only when a receipt reaches a final status (`committed`, `quarantined`, `rejected` or `ignored`); claim, stage and release write none, and a claim removes any `expiresAt` present. `reopen` is a consistent read of the item followed by a single conditional update from `quarantined` to `processing`, conditional on the status and on the `table` that was read, so a receipt replaced in between is not reopened. It clears the holder (`token` and `leaseUntil`), `updatedAt`, `pendingEnvelopes` and the outcome attributes (including `partition` and `partitionTable`), keeps `table` and `gsi1sk`, and moves `gsi1pk` to the `#reopened` partition of its table (a quarantine without a table touches no `gsi1` attribute). Receipts are never deleted. `reopen_rewritten(version, evidence)` (a repeated generation overwritten in S3) returns false without a request for a `v:` generation or for empty evidence. Otherwise it is a consistent read of `status`, the write evidence mark and `writeOrdinal`, the domain decision on what was read (it applies only to a final receipt whose recorded write is older than the evidence, comparing `writeSequencer` when both sides have one and otherwise `writeLastModified`), and, when it applies, one update conditional on exactly what was read (an absent attribute must still be absent). A lost race re-reads and decides again, at most 3 attempts, then raises `TransientError`. The update returns the item to `processing`, records the merged mark, adds 1 to `writeOrdinal`, replaces the sequencer and last modified inside `claimedObject` with those of the evidence, and clears the holder and outcome attributes like `reopen`, plus `table`, `gsi1pk` and `gsi1sk`, so the generation lists in no index until it completes again. A final item without `claimedObject`, or a stored number that cannot be decoded, raises `StateError` naming the item's `pk` and `sk`.

This block is the machine-readable summary of this section; the IaC test `src/iac/test/InterfacesContract.test.ts` compares it with the synthesized example template.

```json crawlio-dynamodb
{
    "tables": {
        "state": {
            "keySchema": {
                "partitionKey": {
                    "name": "pk",
                    "type": "S"
                },
                "sortKey": {
                    "name": "sk",
                    "type": "S"
                }
            },
            "billingMode": "PAY_PER_REQUEST",
            "pointInTimeRecovery": true,
            "deletionProtection": true,
            "sse": true,
            "ttlAttribute": null,
            "globalSecondaryIndexes": [
                {
                    "name": "gsi1",
                    "partitionKey": {
                        "name": "gsi1pk",
                        "type": "S"
                    },
                    "sortKey": {
                        "name": "gsi1sk",
                        "type": "S"
                    },
                    "projection": "ALL"
                }
            ]
        },
        "objects": {
            "keySchema": {
                "partitionKey": {
                    "name": "pk",
                    "type": "S"
                },
                "sortKey": {
                    "name": "sk",
                    "type": "S"
                }
            },
            "billingMode": "PAY_PER_REQUEST",
            "pointInTimeRecovery": true,
            "deletionProtection": true,
            "sse": true,
            "ttlAttribute": "expiresAt",
            "globalSecondaryIndexes": [
                {
                    "name": "gsi1",
                    "partitionKey": {
                        "name": "gsi1pk",
                        "type": "S"
                    },
                    "sortKey": {
                        "name": "gsi1sk",
                        "type": "S"
                    },
                    "projection": "ALL"
                }
            ]
        }
    }
}
```

## 5. Domain event envelope

```json
{
  "id": "<deterministic idempotency key>",
  "type": "PartitionAvailable | SchemaChanged | SchemaChangeProposed | SchemaQuarantined | ObjectRejected | PartitionEmptyCandidate | PartitionRemoved | LayoutViolation",
  "schemaVersion": 1,
  "occurredAt": "2026-10-27T19:05:00Z",
  "deployment": "example-prod",
  "database": "example_lake",
  "table": "inventory",
  "crawlioVersion": "0.1.0",
  "mode": "active | shadow",
  "origin": "notification | reconcile | operator",
  "correlationId": "<sqs message id or run id>",
  "detail": {}
}
```
`PartitionAvailable.detail` = `{ partition: {name: value}, location, objects: [{ key, size, etag, versionId, recordCount, recordCountQuality }] }` for the committed batch; `versionId` is the S3 version id, or null when the source is unversioned, and it is not part of the event id. Events carry no checksums. One `PartitionAvailable` envelope lists at most 50 objects; a batch with more objects in one partition emits several envelopes, and each receipt stages only the envelope that lists its own object (plus the schema events its object caused). This keeps staged receipts and EventBridge entries small at any batch size. `id` = sha256 of a compact JSON array of the event type and its identifying fields (for `PartitionAvailable`: table, partition values, sorted `[object uri, generation]` pairs). `generation` is the typed object generation of §4: `v:<versionId>` when S3 supplies a real version id (a `"null"` id is ignored), `s:sha256:<checksum>` in SHA-256 mode, otherwise `e:<etag>` with quotes stripped. Object identity is key + generation; the S3 sequencer is carried as metadata only. Notifications carry the version id, and reconcile issues a HEAD for each object it replays, so both produce the same generation (A10). Change kinds in `detail` use the same camelCase names as the config (`columnAdded`, ...).

`origin`: `notification` (S3 event), `reconcile` (scheduled or CLI reconcile), `operator` (CLI `schema refresh` and `rollback`). `SchemaChanged.detail.cause`: `ingest | bootstrap | refresh | rollback`; a bootstrap (table created from the first file) is a `SchemaChanged` whose changes are `columnAdded` for every column. `SchemaChangeProposed.detail.changes[]` carries `requested`, `effective` and `reason` (e.g. `readerUnsafe:parquet:int->bigint`). `ObjectRejected.detail.reason` is free text, except the fixed value `checksumMissing` when SHA-256 mode finds no `ChecksumSHA256`.

Delivery rule (A6): a `ChangeRecord` stays `applying` until its `SchemaChanged` envelope was accepted by every matching sink, and a partition's state becomes `removed` only after `PartitionRemoved` was accepted. A retry that finds the catalog already changed therefore re-emits the same event id instead of losing it.
EventBridge mapping: `Source = "crawlio"`, `DetailType = type`, `Detail = envelope`.

## 6. CLI (`crawlio`)

`validate CONFIG` · `explain CONFIG s3://bucket/key` · `plan CONFIG --table T [--since INSTANT | --scope recent|all]` · `reconcile CONFIG [--table T] [--since INSTANT | --scope recent|all] [--apply]` · `versions prune --database D --table T --keep N --export s3://… [--apply]` · `rollback CONFIG --table T --change ID [--apply]` · `schema refresh CONFIG --table T (--from s3://… | --latest N) [--apply] [--readmit]` (A8) · `state compare CONFIG [--table T]` (A12.6). Mutating commands are dry-run unless `--apply`. `--scope recent` (the default) is the `reconcile.lookbackHours` of each table, `--scope all` is every partition, and `--since` and `--scope` exclude each other (exit 2, also for `--scope recent --since X`); `--all` no longer exists. `reconcile` without `--table` builds one runtime and reconciles every configured table in config order: text prints a `table <database>.<table>` heading, the item lines and the count line per table, and `--json` lists every item flat in `items` plus `refusedTables` (`database`, `table`, `error.type`, `error.message`; empty when nothing was refused). A table that raises a refusal error (`NotOwned`, `ReconcileError`, `RepairError`, …) stops with its repaired items kept and a `refused: <ErrorType>: <message>` line, and the run continues with the next table; `OperatorActionRequired` still aborts the run. With `--table` the output and refusals are those of a single table. A `TransientError` from repairing one item reports that item as `retry` (`error.type`, `error.message` in `--json`), counts it as `retry=N` after the repair outcomes and goes on with the other items; a `TransientError` while planning propagates. Exit 1 on any refused table, `report_violation` item or `retry` item (`ok` is false in `--json`). One run draws at most one correlation id, at its first applied item, and stamps every applied item of every table with it; a dry run draws none. `state compare` is read-only: it has no `--apply`, builds its runtime as a dry run, draws no correlation id and writes nothing. With `--table` (`database.table`; a table that is not configured is refused with exit 1) it compares that table, without it every configured table in config order. For each table it prints the `<database>.<table> in sync` or `<database>.<table> out of sync` line, one `  <finding>: <detail>` line per finding (`tableMissing`, `notOwned`, `schemaUnknownToState`, `changeApplying`, `changeUnknownToState`, `changeStatusDisagrees`, `stampMissing`), and then the summary line `<n> tables: <k> in sync, <m> out of sync`. `--json` adds `tables`, one object per table (`table`, `catalogFingerprint`, `catalogVersionId`, `catalogChangeId`, `applyingChangeIds`, `inSync`, `findings`), and `applied` is always false. Exit 0 when every table is in sync, exit 1 when any table has a finding (`ok` is false in `--json`) with every line still written; a `TransientError` or `OperatorActionRequired` from the catalog or the state store propagates.
