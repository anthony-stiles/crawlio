import {
    App,
    Aws,
    CfnCondition,
    CfnDynamicReference,
    CfnDynamicReferenceService,
    Fn,
    SecretValue,
    Stack,
    Token
} from 'aws-cdk-lib';
import { EventBus, IEventBus } from 'aws-cdk-lib/aws-events';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { StringParameter } from 'aws-cdk-lib/aws-ssm';
import {
    KNOWN_PREFIX,
    OTHER_DEFECT_MESSAGE,
    STAGE,
    STAGE_CONTEXT_KEY,
    cfnParameterValue,
    contextText,
    crawlioWith,
    crawlioWithState,
    importedBucket,
    serialized,
    stateWith,
    withoutEncodedTokens
} from './support/AuthorizationScenarios';
import {
    CONFIG_KEY,
    CrawlioFixture,
    LAKE_BUCKET_NAME,
    LANDING_BUCKET_NAME,
    LANDING_PREFIXES
} from './support/CrawlioFixture';
import { s3SendersOf } from './support/S3Senders';
import { ScratchApps } from './support/ScratchApps';
import { messageThrownBy } from './support/ThrownMessage';

interface Placement<Resource> {
    readonly path: string;
    readonly place: (app: App, supply: (stack: Stack) => Resource) => void;
}

interface Supplier<Resource> {
    readonly description: string;
    readonly supply: (stack: Stack, app: App) => Resource;
}

interface Scenario {
    readonly path: string;
    readonly description: string;
    readonly attempt: (app: App) => void;
}

interface DeployTimeText {
    readonly description: string;
    readonly create: (stack: Stack) => string;
}

interface SynthTimeResource {
    readonly description: string;
    readonly literal: string;
    readonly build: (app: App) => CrawlioFixture;
}

const OWNER_ACCOUNT_CONTEXT_KEY = 'ownerAccount';
const OWNER_ACCOUNT = '123456789012';
const BUCKET_NOTIFICATIONS = 'Custom::S3BucketNotifications';
const KEY_ARN_PREFIX = 'arn:aws:kms:us-east-1:123456789012:key/';
const EVENT_BUS_ARN_PREFIX = 'arn:aws:events:us-east-1:123456789012:event-bus/';
const KEY_ARNS = [0, 1, 2, 3].map((position) => `${KEY_ARN_PREFIX}${position}234abcd-12ab-34cd-56ef-1234567890ab`);
const EVENT_BUS_ARNS = [0, 1, 2].map((position) => `${EVENT_BUS_ARN_PREFIX}example-bus-${position}`);
const KEY_INDEXES = [0, 1, 3];
const EVENT_BUS_INDEXES = [1, 2];
const DEPLOY_TIME_KEY_INDEX = 2;

const GUIDANCE: readonly (readonly [string, RegExp])[] = [
    ['to pass a literal', /literal/i],
    ['to pass a resource defined in the same stack', /same stack/i],
    ['to pass a pseudo-parameter', /pseudo[- ]parameter/i],
    ['that props can supply the value', /props/i],
    ['that CDK context can supply the value', /context/i],
    ['that a CfnParameter cannot be used', /CfnParameter/]
];

const PARAMETER_TEXT: DeployTimeText = { description: 'a CfnParameter value', create: cfnParameterValue };

const DEPLOY_TIME_TEXTS: readonly DeployTimeText[] = [
    PARAMETER_TEXT,
    { description: 'a join that contains a CfnParameter value', create: (stack) => Fn.join('-', ['example', cfnParameterValue(stack)]) },
    { description: 'a select over a split CfnParameter value', create: (stack) => Fn.select(0, Fn.split(',', cfnParameterValue(stack))) },
    { description: 'an Fn::Sub over a CfnParameter value', create: (stack) => Fn.sub('example-${Suffix}', { Suffix: cfnParameterValue(stack) }) },
    { description: 'an imported export', create: () => Fn.importValue('example-export') },
    { description: 'an SSM secure dynamic reference', create: () => SecretValue.ssmSecure('/example/lake').unsafeUnwrap() },
    { description: 'an SSM dynamic reference', create: () => new CfnDynamicReference(CfnDynamicReferenceService.SSM, '/example/lake').toString() },
    { description: 'a Secrets Manager dynamic reference', create: () => SecretValue.secretsManager('example-secret', { jsonField: 'lake' }).unsafeUnwrap() },
    { description: 'an SSM string parameter value', create: (stack) => StringParameter.valueForStringParameter(stack, '/example/lake') },
    { description: 'an Fn::If', create: (stack) => Token.asString(Fn.conditionIf(conditionIn(stack).logicalId, 'example-lake', 'example-other')) },
    { description: 'an Fn::FindInMap', create: () => Fn.findInMap('ExampleMap', 'dev', 'lake') },
    { description: 'the stack name pseudo-parameter', create: () => `example-${Aws.STACK_NAME}` }
];

const TEXTS_WITH_OTHER_DEFECTS: readonly DeployTimeText[] = [
    { description: 'an IAM pattern character next to a CfnParameter value', create: (stack) => `example-*-${cfnParameterValue(stack)}` },
    {
        description: 'a character outside the policy character set next to a CfnParameter value',
        create: (stack) => `example-\u20ac-${cfnParameterValue(stack)}`
    },
    { description: 'an uppercase letter and an underscore next to a CfnParameter value', create: (stack) => `Example_Lake_${cfnParameterValue(stack)}` }
];

const LITERAL_DYNAMIC_REFERENCES: readonly DeployTimeText[] = [
    { description: 'a literal dynamic reference', create: () => '{{resolve:ssm:/example/lake}}' },
    { description: 'a dynamic reference inside a longer literal', create: () => 'example-{{resolve:ssm:/example/stage}}' }
];

function conditionIn(stack: Stack): CfnCondition {
    return new CfnCondition(stack, 'DeployTimeCondition', { expression: Fn.conditionEquals('a', 'b') });
}

function otherStackIn(app: App): Stack {
    return new Stack(app, 'OtherStack');
}

function bucketNamedBy({ description, create }: DeployTimeText): Supplier<IBucket> {
    return { description, supply: (stack) => Bucket.fromBucketName(stack, 'DeployTimeBucket', create(stack)) };
}

function keyArnedBy({ description, create }: DeployTimeText): Supplier<IKey> {
    return { description, supply: (stack) => Key.fromKeyArn(stack, 'DeployTimeKey', create(stack)) };
}

function keyIdentifiedBy({ description, create }: DeployTimeText): Supplier<IKey> {
    return { description: `${description} as the key id`, supply: (stack) => Key.fromKeyArn(stack, 'DeployTimeKey', `${KEY_ARN_PREFIX}${create(stack)}`) };
}

function eventBusArnedBy({ description, create }: DeployTimeText): Supplier<IEventBus> {
    return { description, supply: (stack) => EventBus.fromEventBusArn(stack, 'DeployTimeBus', create(stack)) };
}

function eventBusNamedBy({ description, create }: DeployTimeText): Supplier<IEventBus> {
    return {
        description: `${description} as the event bus name`,
        supply: (stack) => EventBus.fromEventBusArn(stack, 'DeployTimeBus', `${EVENT_BUS_ARN_PREFIX}${create(stack)}`)
    };
}

const BUCKET_SUPPLIERS: readonly Supplier<IBucket>[] = [
    ...DEPLOY_TIME_TEXTS.map(bucketNamedBy),
    {
        description: 'a CfnParameter value as a bucket ARN',
        supply: (stack) => Bucket.fromBucketArn(stack, 'DeployTimeBucket', cfnParameterValue(stack))
    },
    {
        description: 'an imported export as a bucket ARN',
        supply: (stack) => Bucket.fromBucketArn(stack, 'DeployTimeBucket', Fn.importValue('example-export'))
    },
    {
        description: 'a bucket of another stack in the same app',
        supply: (_stack, app) => new Bucket(otherStackIn(app), 'OtherBucket')
    },
    {
        description: 'a bucket of another stack with the logical id of a bucket in this stack',
        supply: (stack, app) => {
            new Bucket(stack, 'SharedBucket');

            return new Bucket(otherStackIn(app), 'SharedBucket');
        }
    }
];

const KEY_SUPPLIERS: readonly Supplier<IKey>[] = [
    ...DEPLOY_TIME_TEXTS.map(keyArnedBy),
    ...[PARAMETER_TEXT, ...LITERAL_DYNAMIC_REFERENCES].map(keyIdentifiedBy),
    {
        description: 'a key of another stack in the same app',
        supply: (_stack, app) => new Key(otherStackIn(app), 'OtherKey')
    },
    {
        description: 'a key of another stack with the logical id of a key in this stack',
        supply: (stack, app) => {
            new Key(stack, 'SharedKey');

            return new Key(otherStackIn(app), 'SharedKey');
        }
    }
];

const EVENT_BUS_SUPPLIERS: readonly Supplier<IEventBus>[] = [
    ...DEPLOY_TIME_TEXTS.map(eventBusArnedBy),
    ...[PARAMETER_TEXT, ...LITERAL_DYNAMIC_REFERENCES].map(eventBusNamedBy),
    {
        description: 'a CfnParameter value as an event bus name',
        supply: (stack) => EventBus.fromEventBusName(stack, 'DeployTimeBus', cfnParameterValue(stack))
    },
    {
        description: 'an event bus of another stack in the same app',
        supply: (_stack, app) => new EventBus(otherStackIn(app), 'OtherBus')
    },
    {
        description: 'an event bus of another stack with the logical id of an event bus in this stack',
        supply: (stack, app) => {
            new EventBus(stack, 'SharedBus');

            return new EventBus(otherStackIn(app), 'SharedBus');
        }
    }
];

const BUCKET_SUPPLIERS_WITH_OTHER_DEFECTS: readonly Supplier<IBucket>[] = TEXTS_WITH_OTHER_DEFECTS.map(bucketNamedBy);
const KEY_SUPPLIERS_WITH_OTHER_DEFECTS: readonly Supplier<IKey>[] = TEXTS_WITH_OTHER_DEFECTS.map(keyArnedBy);
const EVENT_BUS_SUPPLIERS_WITH_OTHER_DEFECTS: readonly Supplier<IEventBus>[] = TEXTS_WITH_OTHER_DEFECTS.map(eventBusArnedBy);

const ACCEPTED_BUCKETS: readonly Supplier<IBucket>[] = [
    { description: 'a literal bucket name', supply: (stack) => Bucket.fromBucketName(stack, 'AcceptedBucket', 'example-lake') },
    { description: 'a literal bucket ARN', supply: (stack) => Bucket.fromBucketArn(stack, 'AcceptedBucket', 'arn:aws:s3:::example-lake') },
    {
        description: 'a bucket ARN built from pseudo-parameters',
        supply: (stack) => Bucket.fromBucketArn(stack, 'AcceptedBucket', `arn:${Aws.PARTITION}:s3:::example-lake`)
    },
    {
        description: 'a bucket name built from every allowed pseudo-parameter',
        supply: (stack) =>
            Bucket.fromBucketName(stack, 'AcceptedBucket', `example-${Aws.PARTITION}-${Aws.REGION}-${Aws.ACCOUNT_ID}-${Aws.URL_SUFFIX}`)
    },
    {
        description: 'a bucket name chosen by a select over a split literal',
        supply: (stack) => Bucket.fromBucketName(stack, 'AcceptedBucket', Fn.select(1, Fn.split(',', 'example-other,example-lake')))
    },
    { description: 'a bucket created in the same stack', supply: (stack) => new Bucket(stack, 'AcceptedBucket') }
];

const ACCEPTED_KEYS: readonly Supplier<IKey>[] = [
    { description: 'a literal key ARN', supply: (stack) => Key.fromKeyArn(stack, 'AcceptedKey', KEY_ARNS[0]) },
    {
        description: 'a key ARN built from pseudo-parameters',
        supply: (stack) =>
            Key.fromKeyArn(
                stack,
                'AcceptedKey',
                `arn:${Aws.PARTITION}:kms:${Aws.REGION}:${Aws.ACCOUNT_ID}:key/1234abcd-12ab-34cd-56ef-1234567890ab`
            )
    },
    { description: 'a key created in the same stack', supply: (stack) => new Key(stack, 'AcceptedKey') }
];

const ACCEPTED_EVENT_BUSES: readonly Supplier<IEventBus>[] = [
    { description: 'an event bus name that is a literal', supply: (stack) => EventBus.fromEventBusName(stack, 'AcceptedBus', 'example-bus') },
    { description: 'a literal event bus ARN', supply: (stack) => EventBus.fromEventBusArn(stack, 'AcceptedBus', EVENT_BUS_ARNS[0]) },
    {
        description: 'an event bus ARN built from pseudo-parameters',
        supply: (stack) =>
            EventBus.fromEventBusArn(
                stack,
                'AcceptedBus',
                `arn:${Aws.PARTITION}:events:${Aws.REGION}:${Aws.ACCOUNT_ID}:event-bus/example-bus`
            )
    },
    { description: 'an event bus created in the same stack', supply: (stack) => new EventBus(stack, 'AcceptedBus') }
];

function keysAround(stack: Stack, index: number, deployTimeKey: IKey): IKey[] {
    return KEY_ARNS.map((arn, position) => (position === index ? deployTimeKey : Key.fromKeyArn(stack, `ListedKey${position}`, arn)));
}

function eventBusesAround(stack: Stack, index: number, deployTimeBus: IEventBus): IEventBus[] {
    return EVENT_BUS_ARNS.map((arn, position) =>
        position === index ? deployTimeBus : EventBus.fromEventBusArn(stack, `ListedBus${position}`, arn)
    );
}

const BUCKET_PLACEMENTS: readonly Placement<IBucket>[] = [
    {
        path: 'config.bucket',
        place: (app, supply) => crawlioWith(app, (stack) => ({ config: { bucket: supply(stack), key: CONFIG_KEY }}))
    },
    {
        path: 'dataLocations[0].bucket',
        place: (app, supply) =>
            crawlioWith(app, (stack) => ({
                dataLocations: [
                    { bucket: supply(stack), prefixes: [KNOWN_PREFIX]},
                    { bucket: importedBucket(stack, 'OwnLanding', LANDING_BUCKET_NAME), prefixes: LANDING_PREFIXES }
                ]
            }))
    },
    {
        path: 'dataLocations[1].bucket',
        place: (app, supply) =>
            crawlioWith(app, (stack) => ({
                dataLocations: [
                    { bucket: importedBucket(stack, 'OwnLake', LAKE_BUCKET_NAME), prefixes: [KNOWN_PREFIX]},
                    { bucket: supply(stack), prefixes: LANDING_PREFIXES }
                ]
            }))
    },
    {
        path: 'archiveBucket',
        place: (app, supply) => stateWith(app, (stack) => ({ archiveBucket: supply(stack) }))
    },
    {
        path: 'receiveFrom bucket',
        place: (app, supply) => {
            const fixture = crawlioWith(app, () => ({}));

            fixture.crawlio.receiveFrom(supply(fixture.stack), KNOWN_PREFIX);
        }
    }
];

function keyPlacementAt(index: number): Placement<IKey> {
    return {
        path: `dataEncryptionKeys[${index}]`,
        place: (app, supply) => crawlioWith(app, (stack) => ({ dataEncryptionKeys: keysAround(stack, index, supply(stack)) }))
    };
}

function eventBusPlacementAt(index: number): Placement<IEventBus> {
    return {
        path: `eventBuses[${index}]`,
        place: (app, supply) => crawlioWith(app, (stack) => ({ eventBuses: eventBusesAround(stack, index, supply(stack)) }))
    };
}

const KEY_PLACEMENTS: readonly Placement<IKey>[] = [keyPlacementAt(DEPLOY_TIME_KEY_INDEX)];
const EVENT_BUS_PLACEMENTS: readonly Placement<IEventBus>[] = [eventBusPlacementAt(0)];

function scenariosOf<Resource>(placements: readonly Placement<Resource>[], suppliers: readonly Supplier<Resource>[]): Scenario[] {
    return suppliers.flatMap(({ description, supply }) =>
        placements.map(({ path, place }) => ({
            path,
            description,
            attempt: (app: App) => place(app, (stack) => supply(stack, app))
        }))
    );
}

const REJECTED: readonly Scenario[] = [
    ...scenariosOf(BUCKET_PLACEMENTS, BUCKET_SUPPLIERS),
    ...scenariosOf(KEY_PLACEMENTS, KEY_SUPPLIERS),
    ...scenariosOf(EVENT_BUS_PLACEMENTS, EVENT_BUS_SUPPLIERS)
];

const REJECTED_WITH_OTHER_DEFECTS: readonly Scenario[] = [
    ...scenariosOf(BUCKET_PLACEMENTS, BUCKET_SUPPLIERS_WITH_OTHER_DEFECTS),
    ...scenariosOf(KEY_PLACEMENTS, KEY_SUPPLIERS_WITH_OTHER_DEFECTS),
    ...scenariosOf(EVENT_BUS_PLACEMENTS, EVENT_BUS_SUPPLIERS_WITH_OTHER_DEFECTS)
];

const ACCEPTED: readonly Scenario[] = [
    ...scenariosOf(BUCKET_PLACEMENTS, ACCEPTED_BUCKETS),
    ...scenariosOf(KEY_PLACEMENTS, ACCEPTED_KEYS),
    ...scenariosOf(EVENT_BUS_PLACEMENTS, ACCEPTED_EVENT_BUSES)
];

const PARAMETER_SCENARIOS: readonly Scenario[] = [
    ...scenariosOf(BUCKET_PLACEMENTS, [bucketNamedBy(PARAMETER_TEXT)]),
    ...scenariosOf(KEY_PLACEMENTS, [keyArnedBy(PARAMETER_TEXT)]),
    ...scenariosOf(EVENT_BUS_PLACEMENTS, [eventBusArnedBy(PARAMETER_TEXT)])
];

const PARAMETER_KEYS_BY_INDEX: readonly Scenario[] = KEY_INDEXES.flatMap((index) => scenariosOf([keyPlacementAt(index)], [keyArnedBy(PARAMETER_TEXT)]));
const PARAMETER_EVENT_BUSES_BY_INDEX: readonly Scenario[] = EVENT_BUS_INDEXES.flatMap((index) =>
    scenariosOf([eventBusPlacementAt(index)], [eventBusArnedBy(PARAMETER_TEXT)])
);

const SYNTH_TIME_RESOURCES: readonly SynthTimeResource[] = [
    {
        description: 'config bucket',
        literal: `example-config-${STAGE}`,
        build: (app) =>
            crawlioWith(app, (stack) => ({
                config: { bucket: importedBucket(stack, 'OwnConfig', `example-config-${contextText(stack, STAGE_CONTEXT_KEY)}`), key: CONFIG_KEY }
            }))
    },
    {
        description: 'data bucket',
        literal: `example-lake-${STAGE}`,
        build: (app) =>
            crawlioWith(app, (stack) => ({
                dataLocations: [
                    { bucket: importedBucket(stack, 'OwnLake', `example-lake-${contextText(stack, STAGE_CONTEXT_KEY)}`), prefixes: [KNOWN_PREFIX]}
                ]
            }))
    },
    {
        description: 'archive bucket',
        literal: `example-archive-${STAGE}`,
        build: (app) =>
            crawlioWithState(app, (stack) => ({
                archiveBucket: importedBucket(stack, 'OwnArchive', `example-archive-${contextText(stack, STAGE_CONTEXT_KEY)}`)
            }))
    },
    {
        description: 'bucket given to receiveFrom',
        literal: `example-source-${STAGE}`,
        build: (app) => {
            const fixture = crawlioWith(app, () => ({}));

            fixture.crawlio.receiveFrom(
                importedBucket(fixture.stack, 'OwnSource', `example-source-${contextText(fixture.stack, STAGE_CONTEXT_KEY)}`),
                KNOWN_PREFIX
            );

            return fixture;
        }
    },
    {
        description: 'owner account',
        literal: OWNER_ACCOUNT,
        build: (app) => {
            const fixture = crawlioWith(app, () => ({}));

            fixture.crawlio.receiveFrom(fixture.lakeBucket, KNOWN_PREFIX, { ownerAccount: contextText(fixture.stack, OWNER_ACCOUNT_CONTEXT_KEY) });

            return fixture;
        }
    },
    {
        description: 'event bus',
        literal: `example-bus-${STAGE}`,
        build: (app) =>
            crawlioWith(app, (stack) => ({
                eventBuses: [EventBus.fromEventBusName(stack, 'OwnBus', `example-bus-${contextText(stack, STAGE_CONTEXT_KEY)}`)]
            }))
    },
    {
        description: 'encryption key',
        literal: `${KEY_ARN_PREFIX}${STAGE}-1234abcd`,
        build: (app) =>
            crawlioWith(app, (stack) => ({
                dataEncryptionKeys: [Key.fromKeyArn(stack, 'OwnKey', `${KEY_ARN_PREFIX}${contextText(stack, STAGE_CONTEXT_KEY)}-1234abcd`)]
            }))
    }
];

function expectDeployTimeRejection(message: string, path: string): void {
    expect(message).toContain(path);
    expect(withoutEncodedTokens(message)).toMatch(/CfnParameter/);
}

function expectNothingReceived(fixture: CrawlioFixture): void {
    expect(fixture.resources.ofType(BUCKET_NOTIFICATIONS)).toHaveLength(0);
    expect(s3SendersOf(fixture).size).toBe(0);
}

describe('authorization resources known at synth time', () => {
    let apps: ScratchApps;

    beforeAll(() => {
        apps = ScratchApps.create('authorizationResourceLiterals');
    });

    afterAll(() => {
        apps.remove();
    });

    describe('inputs that are only known at deploy time', () => {
        it.each(REJECTED)('rejects $description as $path', ({ path, attempt }) => {
            const message = messageThrownBy(() => attempt(apps.newApp()));

            expectDeployTimeRejection(message, path);
        });

        describe.each(PARAMETER_SCENARIOS)('rejecting $path', ({ attempt }) => {
            it.each(GUIDANCE)('says %s', (_label, pattern) => {
                const message = messageThrownBy(() => attempt(apps.newApp()));

                expect(withoutEncodedTokens(message)).toMatch(pattern);
            });
        });

        describe.each([
            ['dataEncryptionKeys', PARAMETER_KEYS_BY_INDEX],
            ['eventBuses', PARAMETER_EVENT_BUSES_BY_INDEX]
        ])('in a list of otherwise valid %s', (list, scenarios) => {
            it.each(scenarios)('names $path and no other index', ({ path, attempt }) => {
                const message = messageThrownBy(() => attempt(apps.newApp()));

                expectDeployTimeRejection(message, path);
                expect(message).not.toMatch(new RegExp(`${list}\\[(?!${path.slice(list.length + 1)})`));
            });
        });

        it('leaves the template without notifications and without a statement for S3 when receiveFrom rejects the bucket', () => {
            const fixture = crawlioWith(apps.newApp(), () => ({}));
            const deployTimeBucket = bucketNamedBy(PARAMETER_TEXT).supply(fixture.stack, apps.newApp());

            messageThrownBy(() => fixture.crawlio.receiveFrom(deployTimeBucket, KNOWN_PREFIX));

            expectNothingReceived(fixture);
        });
    });

    describe('the token check comes before every other check of the same value', () => {
        it.each(REJECTED_WITH_OTHER_DEFECTS)('reports the deploy-time input rather than $description in $path', ({ path, attempt }) => {
            const message = messageThrownBy(() => attempt(apps.newApp()));

            expectDeployTimeRejection(message, path);
            expect(message).not.toMatch(OTHER_DEFECT_MESSAGE);
        });
    });

    describe('values that stay accepted', () => {
        it.each(ACCEPTED)('accepts $description as $path', ({ attempt }) => {
            expect(() => attempt(apps.newApp())).not.toThrow();
        });

        it.each(SYNTH_TIME_RESOURCES)('accepts the $description computed from CDK context at synth time', ({ build, literal }) => {
            const fixture = build(apps.newApp({ [STAGE_CONTEXT_KEY]: STAGE, [OWNER_ACCOUNT_CONTEXT_KEY]: OWNER_ACCOUNT }));

            expect(serialized(fixture)).toContain(literal);
        });
    });
});
