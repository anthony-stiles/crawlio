# crawlio

crawlio keeps the AWS Glue Data Catalog in step with Hive-partitioned data in S3. It is serverless, event-driven and driven by one JSON config document. It is an alternative to scheduled Glue crawlers.

- S3 object notifications arrive through SNS or EventBridge and an SQS queue.
- A Lambda inspects each new file (Parquet footer, CSV or JSON head), checks it against the table contract in the config, and registers the partition.
- Schema changes follow a per-table evolution preset (`auto`, `additive`, `manual`, `strict`). Changes that are not allowed are held as proposals instead of being applied.
- A reconcile workflow repairs partitions that were missed, and a CLI lets an operator validate configs, explain decisions, plan and run reconciles, and roll back schema changes.
- Events are published to the sinks named in the config (log, EventBridge).

The Python runtime is in `src/code/lambda/crawlio`. The TypeScript config model is in `src/models`, and the CDK constructs that deploy crawlio are in `src/iac`.

## Status

Version `0.1.0a1`. This is an alpha release.

- The offline test suites pass: AWS behaviour is tested against in-memory ports, moto and a CDK synth.
- Verification gates 1-10 (the checks that need a real AWS account) are not yet verified in AWS.
- No claim is made about scale. Throughput and cost at large volumes have not been measured.

## Requirements

- Node.js 24 or newer and npm
- Python 3.14 and [uv](https://docs.astral.sh/uv/)
- Docker, only for the bundle integrity test

## Quickstart (offline, no AWS account)

```sh
npm ci
uv sync --locked --all-groups
uv run --locked crawlio validate examples/crawlio.config.json
uv run --locked crawlio validate --json examples/minimal.config.json
```

`validate` reads the config document, reports any violations by JSON pointer, and lists the tables it would manage. Nothing is sent to AWS.

Run every check the project has with:

```sh
bash scripts/validate-all.sh
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for what each step does.

## Configuration

- [`examples/crawlio.config.json`](examples/crawlio.config.json): a full config with three tables, partition keys, evolution presets and exclusions.
- [`examples/minimal.config.json`](examples/minimal.config.json): the smallest valid config.
- [`documentation/architecture/interfaces.md`](documentation/architecture/interfaces.md): the config schema, event envelopes, state tables, IAM and the CLI.
- [`documentation/architecture/decisions.md`](documentation/architecture/decisions.md): the design decisions and the reasons for them.
- [`documentation/architecture/runtime-design.md`](documentation/architecture/runtime-design.md): how the Python runtime is put together.
- [`src/iac/README.md`](src/iac/README.md): deploying with the CDK constructs, including the recovery runbook.

## Limits / not yet implemented

Failure handling and AWS errors:

- AWS client errors are not classified as transient or as needing operator action.
- An S3 404 (NoSuchKey or NoSuchVersion) is not mapped to "object removed", and an S3 403 is not mapped to "operator action required".
- A sink-rejected tableMissing quarantine event is never published if the table appears before the retry.
- A crash while splitting a batch within one partition can announce a second PartitionAvailable id.
- Repair re-decides instead of replaying the recorded intent.

Receipts and rewrites:

- The receipt store cannot list publishing receipts and has no index for them, so the alarm on the oldest publishing receipt has no data.
- Claim evidence is not implemented. A stale redelivery that resumes a reopened rewrite can leave the receipt's last-modified time empty, so a later reconcile-only rewrite of that object goes undetected until the next sequenced notification.
- A rewrite in the same second as the original is not detected on the reconcile path, and an unversioned overwrite with identical bytes stays a duplicate.
- Same-second writes where one side has no sequencer, a sequencer-only mark against a later HEAD-only write, and a bare write ordinal against a time-only mark are not told apart.
- A catalog table's change id returns a blank parameter verbatim instead of treating it as missing.

Reconcile:

- Reconcile does not replay listed objects through the fenced ingest path. It registers them without inspecting them, and it does not replay staged or claimed receipts.
- Reconcile run summaries load each results file whole, with a 64 MiB cap, until streaming reads land.
- Coverage checkpoints and a last-committed time per table are not built.
- There is no TableStale alarm.
- There are no end-to-end tests for a versioned overwrite between footer reads, a reconcile after a mid-read overwrite, or a staged replay after an object change.

Schema changes:

- Resume, conflict and write-ahead decide whether a change landed by catalog version id and fingerprint, not by the change stamp, so a landed change can be superseded or replayed as a ghost.
- Two attempts with the same observation and base can share one change id with different targets.
- A proposal decided together with an evolution is lost if the process dies between the catalog write and the proposal record.
- Replays do not reuse the provenance of the first emission, so a sink that filters by origin can miss a replayed SchemaChanged event. Rollback still detects landing by version movement.
- Refresh selection may not be idempotent: an immediate replan can differ, the first attempt can read a newer base, and a recorded change can cite a sample file that the retry excluded.
- Status transitions are read then write, so concurrent approve, abandon and supersede can overwrite each other.
- Precedence between all-void Parquet columns and a typed observation is provisional.
- Dotted paths are ambiguous between a nested field `p.q` and a column named `p.q`.
- A change stamp removed or copied outside crawlio, and Glue version ids that restart after a table is dropped, are not detected.

Metrics and operator tools:

- Per-table metrics carry no Table dimension, so StuckChanges is account-wide.
- `crawlio receipts republish` is not shipped. Publishing receipts are recovered only by redelivery or reconcile.
- There is no JSON metric-catalog parity fixture.
- Metric names mix PascalCase and camelCase.
- The ResultWriterV2 CDK deprecation warning is still emitted at synth.

## Security

See [SECURITY.md](SECURITY.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).