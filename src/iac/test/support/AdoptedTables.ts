import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioExistingTables, CrawlioState } from '../../lib';
import { ARCHIVE_BUCKET_NAME, CrawlioFixture, createFixtureWithState } from './CrawlioFixture';

export const STATE_TABLE_NAME = 'example-state-restored';
export const OBJECTS_TABLE_NAME = 'example-objects-restored';
export const ADOPTED: CrawlioExistingTables = { stateTableName: STATE_TABLE_NAME, objectsTableName: OBJECTS_TABLE_NAME };

export function tableArn(tableName: string): string {
    return `arn:{{Ref:AWS::Partition}}:dynamodb:{{Ref:AWS::Region}}:{{Ref:AWS::AccountId}}:table/${tableName}`;
}

export function adoptedFixture(): CrawlioFixture {
    return createFixtureWithState((stack) =>
        new CrawlioState(stack, 'State', {
            archiveBucket: Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME),
            existingTables: ADOPTED
        })
    );
}
