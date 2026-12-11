import { Duration } from 'aws-cdk-lib';

export const INGEST_TIMEOUT = Duration.minutes(5);
export const INGEST_BATCHING_WINDOW = Duration.seconds(0);
export const LIST_TABLES_TIMEOUT = Duration.minutes(1);
export const PLAN_TABLE_TIMEOUT = Duration.minutes(15);
export const APPLY_PARTITION_TIMEOUT = Duration.minutes(5);
export const SUMMARIZE_RUN_TIMEOUT = Duration.minutes(15);
export const RECONCILE_TABLE_TIMEOUT = Duration.hours(6);
export const RECONCILE_ALL_TIMEOUT = Duration.hours(23);
