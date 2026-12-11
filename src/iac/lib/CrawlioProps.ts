import { Code } from 'aws-cdk-lib/aws-lambda';
import { IEventBus, Schedule } from 'aws-cdk-lib/aws-events';
import { IKey } from 'aws-cdk-lib/aws-kms';
import { IBucket } from 'aws-cdk-lib/aws-s3';
import { ITopic } from 'aws-cdk-lib/aws-sns';
import { CrawlioState } from './CrawlioState';

export type CrawlioLogLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR';

export interface CrawlioConfigLocation {
    readonly bucket: IBucket;
    readonly key: string;
}

export interface CrawlioDataLocation {
    readonly bucket: IBucket;
    readonly prefixes: readonly string[];
}

export interface CrawlioCatalogDatabase {
    readonly name: string;
    readonly tables?: readonly string[];
    readonly exclusive?: boolean;
}

export interface CrawlioCatalogScope {
    readonly databases: readonly CrawlioCatalogDatabase[];
}

export interface ReceiveFromOptions {
    readonly ownerAccount?: string;
}

export interface CrawlioProps {
    readonly code: Code;
    readonly config: CrawlioConfigLocation;
    readonly state: CrawlioState;
    readonly dataLocations: readonly CrawlioDataLocation[];
    readonly catalog: CrawlioCatalogScope;
    readonly dataEncryptionKeys?: readonly IKey[];
    readonly eventBuses?: readonly IEventBus[];
    readonly alarmTopic?: ITopic;
    readonly reconcileSchedule?: Schedule;
    readonly maximumConcurrency?: number;
    readonly managedPolicyQuota?: number;
    readonly reconcileItemConcurrency?: number;
    readonly reconcileTableConcurrency?: number;
    readonly reconcileToleratedFailurePercentage?: number;
    readonly memorySize?: number;
    readonly dryRun?: boolean;
    readonly logLevel?: CrawlioLogLevel;
}
