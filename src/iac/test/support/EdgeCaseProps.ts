import { Stack } from 'aws-cdk-lib';
import { EventBus, IEventBus } from 'aws-cdk-lib/aws-events';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioCatalogDatabase, CrawlioDataLocation } from '../../lib';

export function sequence(count: number): number[] {
    return Array.from({ length: count }, (_unused, index) => index);
}

export function repeated<T>(items: readonly T[], times: number): T[] {
    return sequence(times).flatMap(() => items);
}

export function catalogDatabases(count: number, tablesPerDatabase: number): CrawlioCatalogDatabase[] {
    return sequence(count).map((index) => ({
        name: `edge_database_${index}`,
        tables: sequence(tablesPerDatabase).map((tableIndex) => `edge_table_${tableIndex}`)
    }));
}

export function tablePrefixes(count: number): string[] {
    return sequence(count).map((index) => `lake/table_${index}/`);
}

export function eventBusArn(name: string): string {
    return `arn:aws:events:us-east-1:123456789012:event-bus/${name}`;
}

export function keyArn(name: string): string {
    return `arn:aws:kms:us-east-1:123456789012:key/${name}`;
}

export function importEventBuses(stack: Stack, owner: string, names: readonly string[]): IEventBus[] {
    return names.map((name, index) => EventBus.fromEventBusArn(stack, `${owner}EventBus${index}`, eventBusArn(name)));
}

export function importKeys(stack: Stack, owner: string, names: readonly string[]): IKey[] {
    return names.map((name, index) => Key.fromKeyArn(stack, `${owner}Key${index}`, keyArn(name)));
}

export function distinctNames(count: number, stem: string): string[] {
    return sequence(count).map((index) => `${stem}-${index}`);
}

export function bucketLocations(stack: Stack, count: number, prefixesPerBucket: number): CrawlioDataLocation[] {
    return sequence(count).map((index) => ({
        bucket: Bucket.fromBucketName(stack, `EdgeBucket${index}`, `edge-bucket-${index}`),
        prefixes: tablePrefixes(prefixesPerBucket)
    }));
}
