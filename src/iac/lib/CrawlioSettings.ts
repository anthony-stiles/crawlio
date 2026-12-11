import { Duration } from 'aws-cdk-lib';
import { Schedule } from 'aws-cdk-lib/aws-events';
import { CrawlioLogLevel, CrawlioProps } from './CrawlioProps';
import { ManagedPolicyQuota } from './ManagedPolicyQuota';

const DEFAULT_MAXIMUM_CONCURRENCY = 10;
const DEFAULT_RECONCILE_ITEM_CONCURRENCY = 5;
const DEFAULT_RECONCILE_TABLE_CONCURRENCY = 2;
const DEFAULT_RECONCILE_TOLERATED_FAILURE_PERCENTAGE = 0;
const DEFAULT_MEMORY_SIZE = 1024;
const DEFAULT_LOG_LEVEL: CrawlioLogLevel = 'INFO';
const DEFAULT_RECONCILE_SCHEDULE = Schedule.rate(Duration.days(1));

export class CrawlioSettings {
    readonly maximumConcurrency: number;
    readonly managedPolicyQuota: ManagedPolicyQuota;
    readonly reconcileItemConcurrency: number;
    readonly reconcileTableConcurrency: number;
    readonly reconcileToleratedFailurePercentage: number;
    readonly memorySize: number;
    readonly dryRun: boolean;
    readonly logLevel: CrawlioLogLevel;
    readonly reconcileSchedule: Schedule;

    constructor(props: CrawlioProps) {
        this.maximumConcurrency = props.maximumConcurrency ?? DEFAULT_MAXIMUM_CONCURRENCY;
        this.managedPolicyQuota = new ManagedPolicyQuota(props.managedPolicyQuota);
        this.reconcileItemConcurrency = props.reconcileItemConcurrency ?? DEFAULT_RECONCILE_ITEM_CONCURRENCY;
        this.reconcileTableConcurrency = props.reconcileTableConcurrency ?? DEFAULT_RECONCILE_TABLE_CONCURRENCY;
        this.reconcileToleratedFailurePercentage =
            props.reconcileToleratedFailurePercentage ?? DEFAULT_RECONCILE_TOLERATED_FAILURE_PERCENTAGE;
        this.memorySize = props.memorySize ?? DEFAULT_MEMORY_SIZE;
        this.dryRun = props.dryRun ?? false;
        this.logLevel = props.logLevel ?? DEFAULT_LOG_LEVEL;
        this.reconcileSchedule = props.reconcileSchedule ?? DEFAULT_RECONCILE_SCHEDULE;
    }
}
