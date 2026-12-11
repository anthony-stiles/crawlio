import { Fn } from 'aws-cdk-lib';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioFixture } from './CrawlioFixture';

export const STACK_ENVIRONMENT = { account: '444455556666', region: 'us-east-1' };
export const IMPORTED_BUCKET_ACCOUNT = '111122223333';

export function bucketImportedWithAccount(fixture: CrawlioFixture, account: string): IBucket {
    return Bucket.fromBucketAttributes(fixture.stack, 'AttributeBucket', { bucketName: 'example-attribute-lake', account });
}

export function bucketWithDeployTimeAccount(fixture: CrawlioFixture): IBucket {
    return Bucket.fromBucketAttributes(fixture.stack, 'DeployTimeAccountBucket', {
        bucketName: 'example-deploy-time-lake',
        account: Fn.importValue('example-lake-account')
    });
}
