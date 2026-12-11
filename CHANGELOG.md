# Changelog

All notable changes to this project are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [0.1.0a1]

First alpha release.

### Added

- Config-driven registration of Hive-partitioned S3 data in the AWS Glue Data Catalog.
- A JSON config document with typed models in TypeScript and a matching validator in Python. Both reject the same invalid documents, checked against shared fixtures.
- File inspectors for Parquet, CSV and JSON (plain or gzip), with bounded reads.
- Schema evolution presets (`auto`, `additive`, `manual`, `strict`), held proposals, change records and rollback.
- Receipt-based ingest with retry classes, a dead-letter queue and generation checks that stop mixed metadata when an object is overwritten.
- A reconcile workflow, with a dry-run default, that repairs partitions which were missed.
- Event sinks for logs and EventBridge.
- Metrics emitted as CloudWatch embedded metrics, and CDK alarms.
- The `crawlio` CLI: `validate`, `explain`, `plan`, `reconcile`, `versions`, `rollback`, `schema` and `state`.
- CDK constructs that deploy the Lambdas, queues, tables, roles and workflows, with least-privilege policies and an offline synth.
- In-memory ports and fault-injecting adapters for offline testing.
- `scripts/validate-all.sh`, which runs every offline gate.

### Known limits

- Verification gates 1-10 are not yet verified in AWS.
- See "Limits / not yet implemented" in the README.
