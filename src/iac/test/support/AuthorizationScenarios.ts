import { App, CfnParameter, Stack } from 'aws-cdk-lib';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState, CrawlioStateProps } from '../../lib';
import { CrawlioFixture } from './CrawlioFixture';
import { CrawlioTestProps } from './CrawlioTestProps';

export const STAGE_CONTEXT_KEY = 'stage';
export const STAGE = 'dev';
export const KNOWN_PREFIX = 'lake/inventory/';
export const OTHER_DEFECT_MESSAGE = /must not contain|must use only characters|must end with|must not start with|must not be empty|at most/;

const ENCODED_TOKEN = /\$\{Token\[[^\]]*\]\}/g;

export function cfnParameterValue(stack: Stack): string {
    return new CfnParameter(stack, 'Unresolved').valueAsString;
}

export function withoutEncodedTokens(message: string): string {
    return message.replace(ENCODED_TOKEN, '');
}

export function importedBucket(stack: Stack, id: string, bucketName: string): IBucket {
    return Bucket.fromBucketName(stack, id, bucketName);
}

export function contextText(stack: Stack, key: string): string {
    const value: unknown = stack.node.tryGetContext(key);
    if (typeof value !== 'string') {
        throw new Error(`Context "${key}" must be a string`);
    }

    return value;
}

export function crawlioWith(app: App, overrides: (stack: Stack) => Partial<CrawlioTestProps>): CrawlioFixture {
    return new CrawlioFixture(overrides, app);
}

export function crawlioWithState(app: App, props: (stack: Stack) => CrawlioStateProps): CrawlioFixture {
    return new CrawlioFixture({}, app, (stack) => new CrawlioState(stack, 'State', props(stack)));
}

export function stateWith(app: App, props: (stack: Stack) => CrawlioStateProps): CrawlioState {
    const stack = new Stack(app, 'StateStack');

    return new CrawlioState(stack, 'State', props(stack));
}

export function serialized(fixture: CrawlioFixture): string {
    return JSON.stringify(fixture.template.toJSON());
}
