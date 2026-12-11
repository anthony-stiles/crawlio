# @crawlio/iac

AWS CDK constructs for deploying crawlio, the serverless, event-driven replacement for AWS Glue crawlers. The package exports two constructs:

- `CrawlioState` creates the DynamoDB `state` and `objects` tables and the archive bucket. The tables and a bucket it creates are retained on stack deletion unless `removalPolicy` says `DESTROY`, and you can supply your own `archiveBucket`. It also owns the archive layout: the `archivePrefix` and the `versionExportRetention` of version-prune exports.
- `Crawlio` creates the ingest queue and its dead-letter queue, five Python 3.14 arm64 Lambda functions (ingest, reconcile-list, reconcile-plan, reconcile-apply, reconcile-summarize), the `ReconcileTable` and `ReconcileAll` state machines with a daily schedule for `ReconcileAll` and a dead-letter queue of its own, one least-privilege role per function and eleven CloudWatch alarms.

Feed the ingest queue with `receiveFrom(bucket, prefix, options)`, which routes S3 object-created, object-removed and lifecycle-expiration notifications under a prefix, or with `subscribeTo(topic)`, which subscribes the queue to an SNS topic with raw message delivery. Calling `receiveFrom` again with the same bucket and prefix does nothing. A prefix that lies inside, or contains, another prefix already received for the same bucket throws and names both prefixes, because S3 rejects overlapping notification filters. Disjoint prefixes keep separate sets of rules. The only option is `ownerAccount`, described under [Notification trust](#notification-trust).

The package peers on `aws-cdk-lib` (`>=2.275.0`) and `constructs` (`>=10.5.0`).

## Usage

```ts
import { Stack, StackProps } from 'aws-cdk-lib';
import { EventBus } from 'aws-cdk-lib/aws-events';
import { Code } from 'aws-cdk-lib/aws-lambda';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { Crawlio, CrawlioState } from '@crawlio/iac';

export class LakeStack extends Stack {
    constructor(scope: Construct, id: string, props?: StackProps) {
        super(scope, id, props);

        const lake = Bucket.fromBucketName(this, 'Lake', 'example-lake');
        const crawlio = new Crawlio(this, 'Crawlio', {
            code: Code.fromAsset('path/to/crawlio-bundle'),
            config: {
                bucket: Bucket.fromBucketName(this, 'Config', 'example-config'),
                key: 'crawlio/crawlio.config.json'
            },
            state: new CrawlioState(this, 'State'),
            dataLocations: [{ bucket: lake, prefixes: ['lake/inventory/', 'lake/rates/'] }],
            catalog: { databases: [{ name: 'example_lake', tables: ['inventory', 'rates'] }] },
            eventBuses: [EventBus.fromEventBusName(this, 'EventBus', 'crawlio-events')],
            alarmTopic: new Topic(this, 'AlarmTopic')
        });

        crawlio.receiveFrom(lake, 'lake/inventory/');
        crawlio.receiveFrom(lake, 'lake/rates/');
    }
}
```

The config document format is defined in `src/models` and illustrated by the files in `examples/`.

## Crawlio props

| Prop | Required | Default | Purpose |
|---|---|---|---|
| `code` | yes | | Lambda code asset containing the crawlio Python package and its dependencies |
| `config` | yes | | S3 `bucket` and `key` of the crawlio config document |
| `state` | yes | | The `CrawlioState` whose tables and archive bucket the functions use |
| `dataLocations` | yes | | Buckets and prefixes the runtime may read; at least one location, each with at least one prefix, and no prefix may be empty because a whole-bucket grant is never needed. A bucket listed in several locations is merged into one |
| `catalog` | yes | | Glue `databases` the runtime may manage, each `{ name, tables?, exclusive? }`; at least one. See [Glue tables](#glue-tables) |
| `dataEncryptionKeys` | no | none | KMS keys that encrypt the data; ingest and reconcile-apply may `kms:Decrypt` with them |
| `eventBuses` | no | none | EventBridge buses ingest and reconcile-apply may publish events to |
| `alarmTopic` | no | none | SNS topic notified when an alarm fires |
| `reconcileSchedule` | no | daily | Schedule for the `ReconcileAll` state machine |
| `maximumConcurrency` | no | `10` | Concurrency of the ingest event source, an integer from 2 to 1000 |
| `managedPolicyQuota` | no | `10` | Managed policies each function role may have attached, an integer from 1 to 20. See [Policy size](#policy-size-and-managedpolicyquota) |
| `reconcileItemConcurrency` | no | `5` | Plan items `ReconcileTable` applies at once, an integer from 1 to 10000 |
| `reconcileTableConcurrency` | no | `2` | Tables `ReconcileAll` reconciles at once, an integer from 1 to 40 |
| `reconcileToleratedFailurePercentage` | no | `0` | Percentage of plan items that may fail before the map fails, a number from 0 to 100 |
| `memorySize` | no | `1024` | Memory in MB for every function |
| `dryRun` | no | `false` | Run without applying catalog changes |
| `logLevel` | no | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |

## Permissions

Every function runs under its own role and gets only what it needs. There is no shared managed policy: crawlio puts the grants in the role's default policy and, when they outgrow the IAM size limits, in `OverflowPolicy` managed policies attached to the same role, as described under [Policy size](#policy-size-and-managedpolicyquota). The only managed policy you see by name for a small deployment is `AWSLambdaBasicExecutionRole`.

| Permission | ingest | list_tables | plan_table | apply_partition | summarize_run |
|---|---|---|---|---|---|
| `s3:GetObject` on the config object | yes | yes | yes | yes | no |
| `s3:GetObject` on the `dataLocations` prefixes | yes | no | no | yes | no |
| `s3:GetObjectVersion` on the `dataLocations` prefixes | yes | no | no | yes | no |
| `s3:ListBucket` on the data buckets, limited to an `s3:prefix` of each `dataLocations` prefix `p` and `p*` | yes | no | yes | yes | no |
| `kms:Decrypt` on `dataEncryptionKeys` | yes | no | no | yes | no |
| Glue read: `GetDatabase`, `GetTable`, `GetTables`, `GetPartitions`, `BatchGetPartition` | yes | no | yes | yes | no |
| Glue write: `CreateTable`, `UpdateTable`, `BatchCreatePartition`, `BatchDeletePartition`, `CreatePartitionIndex` | yes | no | no | yes | no |
| DynamoDB `GetItem` on the state table ARN only, with no index ARN | no | no | yes | no | no |
| DynamoDB `GetItem`, `PutItem`, `UpdateItem` and `Query`, never `DeleteItem`, on the state table, its indexes and the objects table | yes | no | no | yes | no |
| DynamoDB `PutItem` on the state table only | no | no | no | no | yes |
| `s3:GetObject` and `s3:PutObject` on `<archivePrefix>*` | yes | no | no | yes | no |
| `s3:PutObject` on `<archivePrefix>reconcile/*` | no | no | yes | no | no |
| `s3:GetObject` on `<archivePrefix>reconcile/results/*` | no | no | no | no | yes |
| `events:PutEvents` on `eventBuses` | yes | no | no | yes | no |
| Consume messages from the ingest queue only: `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:ChangeMessageVisibility`, `sqs:GetQueueAttributes`, `sqs:GetQueueUrl` | yes | no | no | no | no |
| Deny `glue:DeleteTable`, `glue:BatchDeleteTable` and `glue:DeleteDatabase` on every resource | yes | yes | yes | yes | yes |

Glue grants cover the catalog, each configured database and exactly the tables you list for it, never `*`; only an `exclusive` database gets `table/<database>/*`. The table-version actions (`GetTableVersions`, `BatchDeleteTableVersion`, `DeleteTableVersion`) and `dynamodb:DeleteItem` are never granted to a function, because the runtime never deletes items: reopening a receipt is a conditional update and receipts expire by TTL. `dynamodb:BatchGetItem`, `dynamodb:BatchWriteItem` and `dynamodb:ConditionCheckItem` are never granted to a function or a state machine either, because the runtime calls none of them. The `ReconcileTable` state machine role may read the plan files with `s3:GetObject` on `<archivePrefix>reconcile/*`, write the map results with `s3:PutObject`, `s3:ListMultipartUploadParts` and `s3:AbortMultipartUpload` on `<archivePrefix>reconcile/results/*` only, and redrive the executions of its own state machine. The grants on the objects table name its ARN only, never its indexes, because the objects `gsi1` index is for the CLI. `Query` on the objects table `gsi1` stays ungranted to every role, because readmission and schema refresh run only from the CLI in v0.1.

Listing an event bus, a key or a prefix twice grants exactly what listing it once grants, and the duplicates are dropped. Listing a database twice, or a table twice within a database, throws and names the second entry. A bucket that appears in several `dataLocations` entries is merged into one entry with the union of its prefixes, so each function gets a single `s3:ListBucket` statement per bucket, or several when the bucket has many prefixes. Each statement lists its prefix `p` and the wildcard form `p*` under `StringLike` on `s3:prefix`, which is intended to let a missing object answer 404 instead of 403; the listing is never unconditional and never a bare `*`. This is not yet verified against AWS, because S3 sets `s3:prefix` only on list requests.

### Glue tables

Each entry of `catalog.databases` is `{ name, tables?, exclusive? }`:

```ts
catalog: {
    databases: [
        { name: 'example_lake', tables: ['inventory', 'rates'] },
        { name: 'example_scratch', exclusive: true }
    ]
}
```

- A database that is not `exclusive` must list at least one table in `tables`. The Glue actions apply to the catalog, to the database and to the exact `table/<database>/<table>` ARN of every listed table, and to nothing else in that database. Crawlio never widens a listed table to a wildcard.
- An `exclusive: true` database lists no `tables`. Its actions also apply to `table/<database>/*`, so the runtime may act on every table in the database, including tables created later. Use it only for a database that crawlio owns. Combining `exclusive: true` with `tables`, even an empty list, throws: drop one of them.
- Database names are unique, and table names are unique within a database. The same table name may appear in different databases.
- Names match `^[a-z0-9_]{1,255}$`, the characters Glue accepts for these names in lowercase.

### Policy size and `managedPolicyQuota`

Exact table ARNs make a role's policies grow with the number of tables, so crawlio sizes the policies itself instead of leaving it to CDK, whose overflow splitter estimates every ARN far above its real size. It measures each statement the way IAM counts it, at its worst case, and packs the statements of a role into the default policy first, which holds at most 10,240 characters in total, with some headroom kept for the ingest queue grant added later. What does not fit goes into `PackedOverflowPolicy1`, `PackedOverflowPolicy2` and so on, managed policies attached to the same role, each within 6,144 characters. A statement with many resources, such as the Glue statement, is divided across these policies by resource, repeating its effect and actions, so the grants themselves never change. The same props always produce the same policies, and a small deployment keeps a single default policy and no managed policy besides `AWSLambdaBasicExecutionRole`.

`managedPolicyQuota` is the number of managed policies each function role may have attached, an integer from 1 to 20, and it counts `AWSLambdaBasicExecutionRole`: crawlio adds at most `managedPolicyQuota - 1` overflow policies. IAM allows 10 managed policies per role by default, so raise the account quota for managed policies per role before you set more than 10. For example, one 16-character database name with 16-character table names fits about 650 tables at the default and about 1,300 at 20.

Grants you add to a function role after construction, such as `crawlio.ingestFunction.addToRolePolicy(...)` or `bucket.grantRead(crawlio.ingestFunction)`, are measured the same way when the app is synthesized. Synthesis fails, naming the function and the limit, when the role's inline policies pass 10,240 characters, one of its managed policies passes 6,144, or it has more managed policies than `managedPolicyQuota`.

When the permissions of a function do not fit, construction throws. The message names `managedPolicyQuota` and its value, and the function that overflowed: ingest, apply_partition or plan_table. The remedy is to split the catalog into disjoint deployments by database group. Each group gets its own `Crawlio` construct, with its own role, queue and config, and an SNS subscription filtered on the key prefix of its databases, so that every deployment holds only the tables it manages.

### Object versions

Reads of data objects are pinned to the object version when S3 supplies one, so the ingest and apply_partition roles hold `s3:GetObjectVersion` next to `s3:GetObject`, on the `dataLocations` prefixes only.

### Notification trust

Every `SendMessage` Allow on the ingest queue requires both `aws:SourceArn`, the bucket ARN, and `aws:SourceAccount`. There is no ARN-only Allow. A bucket has exactly one owner account. It defaults to the account of the bucket when that is known, otherwise to the stack account. Set it explicitly with the `ownerAccount` option of `receiveFrom`:

```ts
crawlio.receiveFrom(lake, 'lake/inventory/', { ownerAccount: '123456789012' });
```

`ownerAccount` must be a 12-digit literal. A token or any other value throws. Calling `receiveFrom` again for a bucket with a different owner account throws as well.

### Values written into policies

Databases, tables, data prefixes, the config key and `archivePrefix` end up in policy resources and conditions, where IAM reads `*`, `?` and `$` as patterns or policy variables. Construction throws, naming the property and the value, when `catalog.databases`, a table name, a `dataLocations` prefix, `config.key` or `archivePrefix` contains `*`, `?` or `$`, or any character outside tab, line feed, carriage return and U+0020 to U+00FF, the character set IAM policy documents allow. A `dataLocations` prefix must also not be empty: construction throws and names `dataLocations[i].prefixes[j]`, because a data prefix always lies inside the bucket and a whole-bucket grant is never needed. Database and table names must also match `^[a-z0-9_]{1,255}$`. Values that are not known at synth time are rejected before any other check, as described next.

### Authorization inputs

Every value that ends up in a policy must be known when the app synthesizes:

- the config key, database names, table names, data prefixes and `archivePrefix`;
- `ownerAccount`, a 12-digit literal;
- the source buckets: the config bucket, the `dataLocations` buckets and the `receiveFrom` buckets;
- the archive bucket;
- event bus ARNs and KMS key ARNs.

Accepted values are literals, pseudo-parameters (partition, region, account, URL suffix) and resources defined in the same stack. Rejected are `CfnParameter`s, imports from other stacks and dynamic references. Synth throws, naming the property. Per-stage values, such as a name suffix, come from props or CDK context.

## Data encryption

`dataEncryptionKeys` lists the customer-managed KMS keys that encrypt the objects under `dataLocations`. The ingest and reconcile-apply roles receive `kms:Decrypt` on those key ARNs, and no other function does. `kms:GenerateDataKey` is never granted. With no keys, or an empty list, nothing is granted. The grant is made on the role only and does not edit the key policy, so the key policy must allow the role, as the default key policy does by delegating to IAM.

## Event buses

`eventBuses` lists the buses the `eventbridge` sinks of the config document publish to. Only ingest and reconcile-apply receive `events:PutEvents`, on exactly these buses. Import the default bus like any other bus:

```ts
eventBuses: [EventBus.fromEventBusName(this, 'Default', 'default')]
```

## Fault tolerance

- Every Lambda task in the state machines retries `Lambda.TooManyRequestsException` and `TransientError` with jittered exponential backoff: 2 seconds, rate 2, 6 attempts, at most 30 seconds. CDK also adds a second retry for the Lambda service exceptions (`Lambda.ClientExecutionTimeoutException`, `Lambda.ServiceException`, `Lambda.AWSLambdaException` and `Lambda.SdkClientException`) at 2 seconds, rate 2, 6 attempts, with no maximum delay and no jitter. `States.ALL` is never retried.
- `ReconcileTable` applies the plan items with a Distributed Map that writes its results under `<archivePrefix>reconcile/results/`. A summarize function then records the run. It has no `s3:ListBucket`, so a missing results file answers 403 AccessDenied rather than 404. That maps to `OperatorActionRequired`, is not retried, and the run fails loudly. The execution fails when any plan item failed, and a failure of the map itself is caught, summarized and then fails the execution. `states:RedriveExecution` lets an operator redrive a failed execution.
- `ReconcileAll` catches the failure of a table within the item that started it, so one failing table does not stop the others.
- The schedule rule retries a failed delivery 3 times within one hour, then sends the event to a dead-letter queue of its own, which has an alarm.
- The ingest queue and its dead-letter queue keep messages for 14 days. A message moves to the dead-letter queue after 10 receives. The visibility timeout is 6 times the ingest timeout plus the batching window.

## Alarms

Eleven alarms evaluate one period at a time and treat missing data as not breaching. When `alarmTopic` is set, every alarm notifies it.

| Alarm on | Metric | Fires when |
|---|---|---|
| Dead-letter queue | Visible messages, maximum over 5 minutes | above 0 |
| Schedule dead-letter queue | Visible messages, maximum over 5 minutes | above 0 |
| Ingest function | Errors, sum over 5 minutes | above 0 |
| Ingest queue | Age of the oldest message, maximum over 5 minutes | above 900 seconds |
| Objects table | `Crawlio` / `OldestPublishingReceiptAgeSeconds`, dimension `ObjectsTable`, maximum over 5 minutes | above 3600 seconds |
| `ReconcileTable` state machine | `ExecutionsFailed`, sum over 5 minutes | above 0 |
| `ReconcileTable` state machine | `ExecutionsTimedOut`, sum over 5 minutes | above 0 |
| `ReconcileTable` state machine | `ExecutionsAborted`, sum over 5 minutes | above 0 |
| `ReconcileAll` state machine | `ExecutionsFailed`, sum over 5 minutes | above 0 |
| `ReconcileAll` state machine | `ExecutionsTimedOut`, sum over 5 minutes | above 0 |
| `ReconcileAll` state machine | `ExecutionsAborted`, sum over 5 minutes | above 0 |

## CrawlioState props

| Prop | Required | Default | Purpose |
|---|---|---|---|
| `archiveBucket` | no | a new bucket | Bucket for the archive; crawlio creates a versioned, encrypted, private bucket when omitted. A supplied bucket must not use a customer-managed KMS key, because `kms:GenerateDataKey` is never granted: SSE-S3 (S3-managed encryption) and the AWS-managed `aws/s3` key (`BucketEncryption.KMS_MANAGED`) both work, while a bucket with a customer `encryptionKey` throws at construction, naming the bucket |
| `removalPolicy` | no | `RETAIN` | What happens to the tables and a created bucket when the stack is deleted |
| `pointInTimeRecovery` | no | `true` | Point-in-time recovery on both tables |
| `deletionProtection` | no | `true` | Deletion protection on both tables |
| `acknowledgeRecoveryLoss` | no | `false` | Must be `true` to turn off point-in-time recovery or deletion protection |
| `existingTables` | no | none | `{ stateTableName, objectsTableName }` of tables to adopt, for example point-in-time-restored ones; no tables are created |
| `archivePrefix` | no | `crawlio/` | Prefix of the archive in the bucket, exposed as `state.archivePrefix` |
| `versionExportRetention` | no | none | Days to keep version-prune exports; only for a bucket that `CrawlioState` creates |

`removalPolicy` accepts only `RemovalPolicy.RETAIN` or `RemovalPolicy.DESTROY`. Any other value, such as `SNAPSHOT` or `RETAIN_ON_UPDATE_OR_DELETE`, throws at construction and names the value. `DESTROY` needs deletion protection off, and therefore `acknowledgeRecoveryLoss: true`.

### Tables

Both tables are keyed by `pk` and `sk`, bill per request and are encrypted with an AWS-managed key. Both have point-in-time recovery and deletion protection on by default. Turning either off throws at construction unless `acknowledgeRecoveryLoss` is `true`, so losing the ability to recover is always a deliberate choice. The `objects` table expires receipts through the `expiresAt` attribute.

Each table has a sparse global secondary index `gsi1` keyed by `gsi1pk` and `gsi1sk`, projecting all attributes. Only items that carry both attributes appear in it: the `state` index lists change records by status, and the `objects` index lists final receipts per table and status for the CLI commands `schema refresh --latest` and `--readmit`. The functions may use the `state` index but are not granted the `objects` index.

### Archive layout

`Crawlio` takes the archive location from its `state`, the bucket plus `archivePrefix`, for `CRAWLIO_ARCHIVE_URI` and for every grant. The prefix must not be empty, must not start with `/`, must end with `/` and must be at most 1024 bytes in UTF-8, otherwise construction throws and names `archivePrefix`. It must also pass the checks in [Values written into policies](#values-written-into-policies). Under it the runtime writes three folders:

| Folder | Content |
|---|---|
| `<archivePrefix>snapshots/` | Previous table inputs that were too large to keep in DynamoDB |
| `<archivePrefix>versions/` | Table versions exported by `crawlio versions prune` |
| `<archivePrefix>reconcile/` | Reconcile plan files read by the `ReconcileTable` state machine |

`versionExportRetention` adds one lifecycle rule to a bucket that `CrawlioState` creates. It expires the exports under `<archivePrefix>versions/` after that many days and noncurrent versions there one day after they are replaced. Nothing else expires, so `snapshots/` and `reconcile/` are kept. The duration must be a whole number of days, at least one, otherwise construction throws; an unresolved token such as `Duration.days(parameter.valueAsNumber)` throws too, naming `versionExportRetention`. When you supply your own `archiveBucket`, passing `versionExportRetention` throws: manage lifecycle on your own bucket, and keep it away from `snapshots/` and `reconcile/`.

## Recovery

To recover lost or corrupted table data, restore both DynamoDB tables with point-in-time recovery (PITR) and rebuild what the restore does not cover. A restore creates new tables.

- Must survive: the `CHANGE#` items of the `state` table, which hold approvals and rollback history; the versioned archive bucket; immutable config revisions; pending envelopes; KMS access.
- Rebuildable: `META`, `SCHEMA#`, `PART#`, receipts and `RUN#` items.
- There is no active-active regional promise.

1. Pause the writers. Disable the ingest event source mapping and the reconcile schedule rule, and let the running `ReconcileAll` and `ReconcileTable` executions finish or stop them. The ingest queue keeps the notifications for 14 days.
2. Restore the `state` and `objects` tables to one and the same timestamp with PITR.
3. Adopt the restored tables by passing `existingTables: { stateTableName, objectsTableName }` to `CrawlioState`, then deploy. `CrawlioState` creates no tables and rejects `pointInTimeRecovery`, `deletionProtection` and `acknowledgeRecoveryLoss` together with `existingTables`. A restore carries over neither TTL, PITR nor deletion protection, so on the restored tables re-enable TTL on `expiresAt` (objects table), and PITR and deletion protection (both tables).
4. Reconcile every table against the live catalog with `crawlio reconcile CONFIG --table T --apply`. A single command for all tables, `--scope all`, is not part of the CLI contract yet (CLI command pending).
5. Compare each `META` item, its `fingerprint` and `glueVersionId`, with the catalog table and settle any difference before replaying anything (CLI command pending).
6. Republish the receipts still in `publishing` from their `pendingEnvelopes` (CLI command pending). Event ids are stable, so consumers deduplicate on `id`.
7. Audit the change records and run summaries, then resume the writers: re-enable the ingest event source mapping and the reconcile schedule rule.

## Example app

`bin/iac.ts` synthesizes `CrawlioExampleStack`, which is environment-agnostic and uses only synthetic names. The Lambda code is built from a uv workspace chosen by the CDK context key `crawlio:pythonWorkspace`. A relative path resolves against the working directory (`src/iac`), and the default is `../..`, the repository root. The workspace must contain `pyproject.toml`, `uv.lock` and the crawlio package at `src/code/lambda/crawlio`, or the stack refuses to build and names the directory.

```sh
npx cdk synth
npx cdk synth -c crawlio:pythonWorkspace=<dir>
npx cdk synth -c crawlio:nameSuffix=dev
```

For a per-stage stack, a name suffix is appended to the example database name, giving `example_lake_<suffix>`. It comes from the `nameSuffix` prop of `CrawlioExampleStack` or from the CDK context key `crawlio:nameSuffix`, and the prop wins. The suffix is 1 to 32 characters from `a-z`, `0-9` and `_`. A token, such as a `CfnParameter`, throws and names the source.

### Bundling

`CrawlioPythonCode.fromUvWorkspace(workspaceRoot)`, exported by this package, turns a uv workspace into a Lambda code asset for Python 3.14 on arm64 that you can pass as the `code` prop of `Crawlio`. It exports the locked runtime requirements of the `crawlio` package with their hashes (no dev dependencies), installs only prebuilt `aarch64-manylinux_2_28` wheels with `--require-hashes`, then copies the crawlio sources in. A wheel whose hash differs from `uv.lock` fails the build. The result contains no `__pycache__` directories, no requirements file, and none of the `.lock` file or `bin/` console-script wrappers that `uv pip install --target` leaves behind.

`fromUvWorkspace(workspaceRoot, options)` takes optional `options`. `bundlingToolchain` replaces the default `CRAWLIO_BUNDLING_TOOLCHAIN`, for example to build from a registry mirror of the builder image. A `BundlingToolchain` names the builder image, the `uv` version, the SHA-256 hashes of the `uv` wheels, the Python version, the target platform and the architecture. Before any command runs, synth throws an error that names `bundlingToolchain.<field>` and the offending value when the builder image is not pinned by an `@sha256:` digest, when `uvWheelSha256` is missing or empty or holds a hash that is not 64 lowercase hexadecimal characters, when the `uv` version is not exactly three dot separated numbers such as `0.11.31`, when the Python version is malformed, when the platform is not glibc linux aarch64 (`aarch64-manylinux_<major>_<minor>` or `aarch64-unknown-linux-gnu`), or when the architecture is missing or not arm64. `CRAWLIO_BUNDLING_TOOLCHAIN` is frozen, wheel hashes included, and bundling works from a validated copy of the toolchain, so changing your object later changes neither the bundle nor the asset hash. `runner` replaces how commands run and exists for tests.

- Local bundling runs the `uv` steps on your machine, cross-installing for linux arm64, so it needs `uv` on the `PATH` and network access to PyPI but not Docker. The `uv` on the `PATH` only bootstraps the build: bundling installs the pinned `uv` version into a scratch directory from wheels checked against pinned SHA-256 hashes, requires it to report that version, and runs the export and install steps with it.
- If `uv` is not on the `PATH`, CDK falls back to Docker. It runs the same steps in a uv builder image for `linux/arm64`, which is pinned by `@sha256:` digest and provides the pinned `uv`. Only a failing `uv --version` on the host selects Docker: any later failure, such as a hash mismatch, fails the build.
- The asset hash covers `uv.lock`, the root `pyproject.toml`, the crawlio `pyproject.toml`, the files under `src/code/lambda/crawlio/src/crawlio` (ignoring `__pycache__`), the text of the bundling recipe and the toolchain: the `uv` version and wheel hashes, the builder image digest, the architecture, the Python version and the target platform. Changing the toolchain or the recipe rebuilds the bundle. Changes anywhere else, such as `node_modules`, `.venv` or `src/iac`, do not.

`src/iac/bundling/Dockerfile` mirrors the default builder image so dependency update tooling such as Dependabot can propose new digests. A bump must change the Dockerfile and `CRAWLIO_BUNDLING_TOOLCHAIN.builderImage` together, and a test enforces this.

The unzipped bundle must stay within 230 MiB, which leaves headroom under the 250 MB Lambda limit. `npm run check:bundle` bundles once with local `uv` into `cdk.out/bundle-check/asset`, prints the size in bytes and MiB, and exits with status 1 when it is over the limit or when `uv` is missing. It never uses Docker. `npm run test:docker` is the Docker counterpart: it bundles the repository through the Docker path and checks the result. `npm test` skips it, and it needs a running Docker daemon.

To synthesize without bundling, for example on a machine with neither `uv` nor Docker, set `aws:cdk:bundling-stacks` to an empty list. The asset is then not deployable. The CDK CLI rejects `aws:` keys passed with `-c`, so run the app directly:

```sh
CDK_OUTDIR=cdk.out CDK_CONTEXT_JSON='{"aws:cdk:bundling-stacks":[]}' npx ts-node --prefer-ts-exts bin/iac.ts
```

## Commands

Run from `src/iac`:

- `npm run build` compiles `lib/` to `dist/lib`
- `npm run typecheck` type-checks without emitting
- `npm run lint` runs ESLint
- `npm test` runs the Jest tests
- `npm run test:docker` runs the Docker bundling test, which needs a running Docker daemon
- `npm run synth` synthesizes the example stack, bundling the Python code
- `npm run check:bundle` bundles the Python code once and checks it against the 230 MiB limit

From the repository root, `npm run check` installs dependencies, then builds, type-checks, lints and tests every workspace.
