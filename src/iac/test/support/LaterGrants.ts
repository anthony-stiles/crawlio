import { Stack } from 'aws-cdk-lib';
import { Effect, PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { countFromOne } from './GlueCatalogs';

const LATER_GRANT_ACTIONS = ['s3:GetObject'];

export function bucketsInStack(stack: Stack, count: number): IBucket[] {
    return countFromOne(count).map((number) => new Bucket(stack, `LaterGrantBucket${number}`));
}

export function literalObjectArns(count: number): string[] {
    return countFromOne(count).map((number) => `arn:aws:s3:::example-later-grant-bucket-${number}/exports/*`);
}

export function tokenObjectArns(buckets: readonly IBucket[]): string[] {
    return buckets.map((bucket) => bucket.arnForObjects('exports/*'));
}

export function allowingObjectReads(resources: readonly string[]): PolicyStatement {
    return new PolicyStatement({ effect: Effect.ALLOW, actions: LATER_GRANT_ACTIONS, resources: [...resources]});
}

export function allowingObjectReadsInGroups(resources: readonly string[], groupSize: number): PolicyStatement[] {
    return countFromOne(Math.ceil(resources.length / groupSize)).map((group) =>
        allowingObjectReads(resources.slice((group - 1) * groupSize, group * groupSize))
    );
}
