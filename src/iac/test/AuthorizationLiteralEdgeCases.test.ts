import { App, Aws, CfnParameter, Fn, Lazy, NestedStack, Stack, Stage } from 'aws-cdk-lib';
import { EventBus } from 'aws-cdk-lib/aws-events';
import { Key } from 'aws-cdk-lib/aws-kms';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import {
    KNOWN_PREFIX,
    cfnParameterValue,
    crawlioWith,
    importedBucket,
    stateWith,
    withoutEncodedTokens
} from './support/AuthorizationScenarios';
import { CONFIG_BUCKET_NAME, CONFIG_KEY, LAKE_BUCKET_NAME, LANDING_PREFIXES } from './support/CrawlioFixture';
import { ScratchApps } from './support/ScratchApps';
import { messageThrownBy } from './support/ThrownMessage';

interface RejectedInput {
    readonly description: string;
    readonly path: string;
    readonly attempt: (app: App) => void;
}

const SYNTH_TIME_MESSAGE = /synth time/i;
const KEY_ARN_PREFIX = 'arn:aws:kms:us-east-1:123456789012:key/';
const EVENT_BUS_ARN_PREFIX = 'arn:aws:events:us-east-1:123456789012:event-bus/';
const LITERAL_BUCKET_NAME = 'example-lake';
const LITERAL_BUCKET_ARN = 'arn:aws:s3:::example-lake';
const OWNER_ACCOUNT_REFERENCE = '{{resolve:ssm:/example/account}}';
const SHARED_BUCKET_ID = 'SharedBucket';

function numberParameterIn(stack: Stack): number {
    return new CfnParameter(stack, 'StageNumber', { type: 'Number' }).valueAsNumber;
}

function listParameterIn(stack: Stack): string[] {
    return new CfnParameter(stack, 'StageList', { type: 'CommaDelimitedList' }).valueAsList;
}

function bucketOfAnotherConstructTree(stack: Stack, create: (sharedBucketId: string) => IBucket): IBucket {
    new Bucket(stack, SHARED_BUCKET_ID);

    return create(SHARED_BUCKET_ID);
}

function crawlioWithConfigKey(app: App, key: (stack: Stack) => string): void {
    crawlioWith(app, (stack) => ({ config: { bucket: importedBucket(stack, 'OwnConfig', CONFIG_BUCKET_NAME), key: key(stack) }}));
}

function crawlioWithLakePrefixes(app: App, prefixes: (stack: Stack) => string[]): void {
    crawlioWith(app, (stack) => ({
        dataLocations: [{ bucket: importedBucket(stack, 'OwnLake', LAKE_BUCKET_NAME), prefixes: prefixes(stack) }]
    }));
}

function crawlioWithTables(app: App, tables: (stack: Stack) => string[]): void {
    crawlioWith(app, (stack) => ({ catalog: { databases: [{ name: 'example_lake', tables: tables(stack) }]}}));
}

function crawlioWithConfigBucket(app: App, bucket: (stack: Stack) => IBucket): void {
    crawlioWith(app, (stack) => ({ config: { bucket: bucket(stack), key: CONFIG_KEY }}));
}

function crawlioWithLandingBucket(app: App, bucket: (stack: Stack) => IBucket): void {
    crawlioWith(app, (stack) => ({
        dataLocations: [
            { bucket: importedBucket(stack, 'OwnLake', LAKE_BUCKET_NAME), prefixes: [KNOWN_PREFIX]},
            { bucket: bucket(stack), prefixes: LANDING_PREFIXES }
        ]
    }));
}

function stateWithArchiveBucket(app: App, bucket: (stack: Stack) => IBucket): void {
    stateWith(app, (stack) => ({ archiveBucket: bucket(stack) }));
}

function receivingFromBucket(app: App, bucket: (stack: Stack) => IBucket): void {
    const fixture = crawlioWith(app, () => ({}));

    fixture.crawlio.receiveFrom(bucket(fixture.stack), KNOWN_PREFIX);
}

const REJECTED_LITERAL_TEXTS: readonly RejectedInput[] = [
    {
        description: 'a Number CfnParameter interpolated into the key',
        path: 'config.key',
        attempt: (app) => crawlioWithConfigKey(app, (stack) => `crawlio/${numberParameterIn(stack)}/config.json`)
    },
    {
        description: 'a Number CfnParameter interpolated into a prefix',
        path: 'dataLocations[0].prefixes[0]',
        attempt: (app) => crawlioWithLakePrefixes(app, (stack) => [`lake/${numberParameterIn(stack)}/`])
    },
    {
        description: 'a CommaDelimitedList CfnParameter as the list of prefixes',
        path: 'dataLocations[0].prefixes',
        attempt: (app) => crawlioWithLakePrefixes(app, listParameterIn)
    },
    {
        description: 'a split CfnParameter as the list of tables',
        path: 'catalog.databases[0].tables',
        attempt: (app) => crawlioWithTables(app, (stack) => Fn.split(',', cfnParameterValue(stack)))
    }
];

const REJECTED_RESOURCES: readonly RejectedInput[] = [
    {
        description: 'a Lazy string that produces a CfnParameter value',
        path: 'archiveBucket',
        attempt: (app) =>
            stateWithArchiveBucket(app, (stack) => {
                const parameterValue = cfnParameterValue(stack);

                return Bucket.fromBucketName(stack, 'LazyBucket', Lazy.string({ produce: () => parameterValue }));
            })
    },
    {
        description: 'a dynamic reference joined with a resource of the same stack',
        path: 'dataLocations[1].bucket',
        attempt: (app) =>
            crawlioWithLandingBucket(app, (stack) => {
                const ownBucket = new Bucket(stack, 'OwnBucket');

                return Bucket.fromBucketName(stack, 'ReferencingBucket', Fn.join('', ['{{resolve:ssm:/example/', ownBucket.bucketName, '}}']));
            })
    },
    {
        description: 'a bucket in a nested stack with the logical id of a bucket in this stack',
        path: 'config.bucket',
        attempt: (app) =>
            crawlioWithConfigBucket(app, (stack) =>
                bucketOfAnotherConstructTree(stack, (id) => new Bucket(new NestedStack(stack, 'Nested'), id))
            )
    },
    {
        description: 'a bucket in a stack of another stage with the logical id of a bucket in this stack',
        path: 'archiveBucket',
        attempt: (app) =>
            stateWithArchiveBucket(app, (stack) =>
                bucketOfAnotherConstructTree(stack, (id) => new Bucket(new Stack(new Stage(app, 'OtherStage'), 'StageStack'), id))
            )
    },
    {
        description: 'a join over the name of a bucket in another stack with the logical id of a bucket in this stack',
        path: 'dataLocations[1].bucket',
        attempt: (app) =>
            crawlioWithLandingBucket(app, (stack) =>
                bucketOfAnotherConstructTree(stack, (id) => {
                    const otherBucket = new Bucket(new Stack(app, 'OtherStack'), id);

                    return Bucket.fromBucketName(stack, 'JoinedBucket', Fn.join('-', ['example', otherBucket.bucketName]));
                })
            )
    },
    {
        description: 'a literal bucket name with a CfnParameter bucket ARN',
        path: 'receiveFrom bucket',
        attempt: (app) =>
            receivingFromBucket(app, (stack) =>
                Bucket.fromBucketAttributes(stack, 'MixedBucket', { bucketName: LITERAL_BUCKET_NAME, bucketArn: cfnParameterValue(stack) })
            )
    },
    {
        description: 'a CfnParameter bucket name with a literal bucket ARN',
        path: 'config.bucket',
        attempt: (app) =>
            crawlioWithConfigBucket(app, (stack) =>
                Bucket.fromBucketAttributes(stack, 'MixedBucket', { bucketName: cfnParameterValue(stack), bucketArn: LITERAL_BUCKET_ARN })
            )
    },
    {
        description: 'the stack id pseudo-parameter in a key ARN',
        path: 'dataEncryptionKeys[0]',
        attempt: (app) =>
            crawlioWith(app, (stack) => ({ dataEncryptionKeys: [Key.fromKeyArn(stack, 'StackKey', `${KEY_ARN_PREFIX}${Aws.STACK_ID}`)]}))
    },
    {
        description: 'the no value pseudo-parameter in an event bus ARN',
        path: 'eventBuses[0]',
        attempt: (app) =>
            crawlioWith(app, (stack) => ({
                eventBuses: [EventBus.fromEventBusArn(stack, 'NoValueBus', `${EVENT_BUS_ARN_PREFIX}${Aws.NO_VALUE}`)]
            }))
    }
];

describe('authorization input edge cases', () => {
    let apps: ScratchApps;

    beforeAll(() => {
        apps = ScratchApps.create('authorizationLiteralEdgeCases');
    });

    afterAll(() => {
        apps.remove();
    });

    describe('literal text built from CfnParameter values that are not plain strings', () => {
        it.each(REJECTED_LITERAL_TEXTS)('rejects $description as $path', ({ path, attempt }) => {
            const message = messageThrownBy(() => attempt(apps.newApp()));

            expect(message).toContain(path);
            expect(withoutEncodedTokens(message)).toMatch(SYNTH_TIME_MESSAGE);
        });
    });

    describe('ownerAccount', () => {
        it('rejects a dynamic reference written as literal text', () => {
            const fixture = crawlioWith(apps.newApp(), () => ({}));

            const message = messageThrownBy(() =>
                fixture.crawlio.receiveFrom(fixture.lakeBucket, KNOWN_PREFIX, { ownerAccount: OWNER_ACCOUNT_REFERENCE })
            );

            expect(message).toContain('ownerAccount');
            expect(message).toMatch(SYNTH_TIME_MESSAGE);
        });
    });

    describe('resources that are only known at deploy time', () => {
        it.each(REJECTED_RESOURCES)('rejects $description as $path', ({ path, attempt }) => {
            const message = messageThrownBy(() => attempt(apps.newApp()));

            expect(message).toContain(path);
            expect(withoutEncodedTokens(message)).toMatch(SYNTH_TIME_MESSAGE);
        });

        it('accepts a join of a resource of the same stack, a pseudo-parameter and a literal as config.bucket', () => {
            const attempt = (): void =>
                crawlioWithConfigBucket(apps.newApp(), (stack) => {
                    const ownBucket = new Bucket(stack, 'OwnBucket');

                    return Bucket.fromBucketName(stack, 'ComposedBucket', Fn.join('-', [ownBucket.bucketName, Aws.REGION, 'config']));
                });

            expect(attempt).not.toThrow();
        });
    });
});
