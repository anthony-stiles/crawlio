import { App, Aws, Fn, Lazy, Stack } from 'aws-cdk-lib';
import { Match } from 'aws-cdk-lib/assertions';
import { EventBus } from 'aws-cdk-lib/aws-events';
import { Key } from 'aws-cdk-lib/aws-kms';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { CrawlioCatalogDatabase, CrawlioState } from '../lib';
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
    CONFIG_BUCKET_NAME,
    CONFIG_KEY,
    CrawlioFixture,
    LAKE_BUCKET_NAME,
    LANDING_BUCKET_NAME
} from './support/CrawlioFixture';
import { INGEST_HANDLER } from './support/CrawlioFunctions';
import { ScratchApps } from './support/ScratchApps';
import { messageThrownBy } from './support/ThrownMessage';

interface UnresolvedValue {
    readonly description: string;
    readonly create: (stack: Stack) => string;
}

interface AuthorizationInput {
    readonly path: string;
    readonly construct: (app: App, create: UnresolvedValue['create']) => void;
}

interface SynthTimeInput {
    readonly description: string;
    readonly literal: string;
    readonly build: (app: App) => CrawlioFixture;
}

const KNOWN_DATABASE = 'example_lake';
const SYNTH_TIME_MESSAGE = /synth time/i;
const TOKEN_MESSAGE = /token/i;

const UNRESOLVED_VALUES: readonly UnresolvedValue[] = [
    { description: 'a CfnParameter value', create: cfnParameterValue },
    { description: 'a lazy string', create: () => Lazy.string({ produce: () => 'value' }) },
    { description: 'an Fn.join over a pseudo-parameter', create: () => Fn.join('', ['lake_', Aws.ACCOUNT_ID]) },
    { description: 'a template literal over a pseudo-parameter', create: () => `lake/${Aws.REGION}/` },
    { description: 'an imported export', create: () => Fn.importValue('Exported') },
    { description: 'an Fn.sub substitution', create: () => Fn.sub('lake-${AWS::AccountId}') },
    { description: 'a resource attribute', create: (stack) => new Bucket(stack, 'Unresolved').bucketName }
];

const TOKENS_WITH_OTHER_DEFECTS: readonly UnresolvedValue[] = [
    { description: 'an IAM pattern character next to a token', create: () => `lake/*/${Aws.REGION}/` },
    { description: 'a character outside the policy character set next to a token', create: () => `lake/\u20ac/${Aws.REGION}/` }
];

const ARCHIVE_PREFIXES_WITH_OTHER_DEFECTS: readonly UnresolvedValue[] = [
    { description: 'no trailing slash', create: () => `archive-${Aws.REGION}` },
    { description: 'a leading slash', create: () => `/archive/${Aws.REGION}/` },
    { description: 'more than 1024 bytes', create: () => `${'a'.repeat(1100)}${Aws.REGION}/` }
];

const GUIDANCE: readonly (readonly [string, RegExp])[] = [
    ['that the value must be a literal known at synth time', SYNTH_TIME_MESSAGE],
    ['that the value is an unresolved token', TOKEN_MESSAGE],
    ['that a CfnParameter cannot be used', /CfnParameter/],
    ['that props or CDK context can supply it', /context/]
];

const DYNAMIC_REFERENCE_GUIDANCE = GUIDANCE.filter(([, pattern]) => pattern !== TOKEN_MESSAGE);

const LITERAL_DYNAMIC_REFERENCES: readonly UnresolvedValue[] = [
    { description: 'an SSM dynamic reference as the whole value', create: () => '{{resolve:ssm:/example/lake}}' },
    { description: 'a Secrets Manager dynamic reference as the whole value', create: () => '{{resolve:secretsmanager:example-secret}}' },
    { description: 'an SSM secure dynamic reference inside a longer literal', create: () => 'lake/{{resolve:ssm-secure:/example/stage}}/' },
    { description: 'an SSM dynamic reference between two literals', create: () => 'lake/{{resolve:ssm:/example/stage}}/inventory/' }
];

const DATABASE_INDEXES = [0, 2, 4];
const TABLE_INDEXES = [0, 1, 2];
const KNOWN_TABLE = 'inventory';

function childOf<Child extends Construct>(fixture: CrawlioFixture, id: string, type: new (...args: never[]) => Child): Child {
    const child = fixture.stack.node.findChild(id);
    if (!(child instanceof type)) {
        throw new Error(`Expected ${id} to be a ${type.name}`);
    }

    return child;
}

function crawlioWithOwnerAccount(app: App, ownerAccount: (stack: Stack) => string): CrawlioFixture {
    const fixture = crawlioWith(app, () => ({}));
    fixture.crawlio.receiveFrom(fixture.lakeBucket, KNOWN_PREFIX, { ownerAccount: ownerAccount(fixture.stack) });

    return fixture;
}

function crawlioWithDatabases(app: App, databases: (stack: Stack) => CrawlioCatalogDatabase[]): CrawlioFixture {
    return crawlioWith(app, (stack) => ({ catalog: { databases: databases(stack) }}));
}

function crawlioWithConfigKey(app: App, key: (stack: Stack) => string): CrawlioFixture {
    return crawlioWith(app, (stack) => ({ config: { bucket: importedBucket(stack, 'OwnConfig', CONFIG_BUCKET_NAME), key: key(stack) }}));
}

function crawlioWithLakePrefixes(app: App, prefixes: (stack: Stack) => string[]): CrawlioFixture {
    return crawlioWith(app, (stack) => ({
        dataLocations: [{ bucket: importedBucket(stack, 'OwnLake', LAKE_BUCKET_NAME), prefixes: prefixes(stack) }]
    }));
}

function crawlioWithSecondLocationPrefixes(app: App, prefixes: (stack: Stack) => string[]): CrawlioFixture {
    return crawlioWith(app, (stack) => ({
        dataLocations: [
            { bucket: importedBucket(stack, 'OwnLake', LAKE_BUCKET_NAME), prefixes: [KNOWN_PREFIX]},
            { bucket: importedBucket(stack, 'OwnLanding', LANDING_BUCKET_NAME), prefixes: prefixes(stack) }
        ]
    }));
}

const AUTHORIZATION_INPUTS: readonly AuthorizationInput[] = [
    {
        path: 'config.key',
        construct: (app, create) => crawlioWithConfigKey(app, create)
    },
    {
        path: 'catalog.databases[1]',
        construct: (app, create) =>
            crawlioWithDatabases(app, (stack) => [
                { name: KNOWN_DATABASE, tables: [KNOWN_TABLE]},
                { name: create(stack), tables: [KNOWN_TABLE]}
            ])
    },
    {
        path: 'catalog.databases[1].tables[2]',
        construct: (app, create) =>
            crawlioWithDatabases(app, (stack) => [
                { name: KNOWN_DATABASE, tables: [KNOWN_TABLE]},
                { name: 'example_shared', tables: [KNOWN_TABLE, 'rates', create(stack)]}
            ])
    },
    {
        path: 'dataLocations[0].prefixes[2]',
        construct: (app, create) => crawlioWithLakePrefixes(app, (stack) => [KNOWN_PREFIX, 'lake/rates/', create(stack)])
    },
    {
        path: 'dataLocations[1].prefixes[0]',
        construct: (app, create) => crawlioWithSecondLocationPrefixes(app, (stack) => [create(stack)])
    },
    {
        path: 'archivePrefix',
        construct: (app, create) => stateWith(app, (stack) => ({ archivePrefix: create(stack) }))
    },
    {
        path: 'ownerAccount',
        construct: (app, create) => crawlioWithOwnerAccount(app, create)
    }
];

const LITERAL_TEXT_INPUTS = AUTHORIZATION_INPUTS.filter(({ path }) => path !== 'ownerAccount');
const CATALOG_NAME_INPUTS = LITERAL_TEXT_INPUTS.filter(({ path }) => path.startsWith('catalog.'));
const PREFIX_AND_KEY_INPUTS = LITERAL_TEXT_INPUTS.filter(({ path }) => !path.startsWith('catalog.'));

const SYNTH_TIME_INPUTS: readonly SynthTimeInput[] = [
    {
        description: 'config key',
        literal: `crawlio/${STAGE}/config.json`,
        build: (app) => crawlioWithConfigKey(app, (stack) => `crawlio/${contextText(stack, STAGE_CONTEXT_KEY)}/config.json`)
    },
    {
        description: 'database',
        literal: `example_lake_${STAGE}`,
        build: (app) => crawlioWithDatabases(app, (stack) => [{ name: `example_lake_${contextText(stack, STAGE_CONTEXT_KEY)}`, tables: [KNOWN_TABLE]}])
    },
    {
        description: 'table',
        literal: `inventory_${STAGE}`,
        build: (app) => crawlioWithDatabases(app, (stack) => [{ name: KNOWN_DATABASE, tables: [`inventory_${contextText(stack, STAGE_CONTEXT_KEY)}`]}])
    },
    {
        description: 'data prefix',
        literal: `lake/${STAGE}/`,
        build: (app) => crawlioWithLakePrefixes(app, (stack) => [`lake/${contextText(stack, STAGE_CONTEXT_KEY)}/`])
    },
    {
        description: 'archive prefix',
        literal: `crawlio-${STAGE}/`,
        build: (app) => crawlioWithState(app, (stack) => ({ archivePrefix: `crawlio-${contextText(stack, STAGE_CONTEXT_KEY)}/` }))
    }
];

function expectSynthTimeLiteralRejection(message: string, path: string): void {
    const prose = withoutEncodedTokens(message);

    expect(message).toContain(path);
    expect(prose).toMatch(SYNTH_TIME_MESSAGE);
    expect(prose).toMatch(TOKEN_MESSAGE);
}

function grantedBy(fixture: CrawlioFixture, action: string): string[] {
    return fixture.resources.permissionsOfFunction(INGEST_HANDLER).allowed.granting(action).resources;
}

describe('authorization inputs known at synth time', () => {
    let apps: ScratchApps;

    beforeAll(() => {
        apps = ScratchApps.create('authorizationLiterals');
    });

    afterAll(() => {
        apps.remove();
    });

    describe('unresolved tokens', () => {
        describe.each(UNRESOLVED_VALUES)('given $description', ({ create }) => {
            it.each(AUTHORIZATION_INPUTS)('rejects it as $path', ({ path, construct }) => {
                const message = messageThrownBy(() => construct(apps.newApp(), create));

                expectSynthTimeLiteralRejection(message, path);
            });
        });

        describe.each(AUTHORIZATION_INPUTS)('rejecting $path', ({ construct }) => {
            it.each(GUIDANCE)('says %s', (_label, pattern) => {
                const message = messageThrownBy(() => construct(apps.newApp(), cfnParameterValue));

                expect(withoutEncodedTokens(message)).toMatch(pattern);
            });
        });
    });

    describe('the token check comes before every other check of the same value', () => {
        describe.each(TOKENS_WITH_OTHER_DEFECTS)('given $description', ({ create }) => {
            it.each(AUTHORIZATION_INPUTS)('reports the token rather than the defect in $path', ({ path, construct }) => {
                const message = messageThrownBy(() => construct(apps.newApp(), create));

                expectSynthTimeLiteralRejection(message, path);
                expect(message).not.toMatch(OTHER_DEFECT_MESSAGE);
            });
        });

        describe.each(ARCHIVE_PREFIXES_WITH_OTHER_DEFECTS)('given an archive prefix with $description', ({ create }) => {
            it('reports the token rather than the archive prefix layout', () => {
                const message = messageThrownBy(() => stateWith(apps.newApp(), (stack) => ({ archivePrefix: create(stack) })));

                expectSynthTimeLiteralRejection(message, 'archivePrefix');
                expect(message).not.toMatch(OTHER_DEFECT_MESSAGE);
            });
        });

        it.each(DATABASE_INDEXES)('names index %i of a list of otherwise valid databases', (index) => {
            const databases = ['lake_0', 'lake_1', 'lake_2', 'lake_3', 'lake_4'];

            const message = messageThrownBy(() =>
                crawlioWithDatabases(apps.newApp(), (stack) =>
                    databases.map((name, position) => ({ name: position === index ? cfnParameterValue(stack) : name, tables: [KNOWN_TABLE]}))
                )
            );

            expectSynthTimeLiteralRejection(message, `catalog.databases[${index}]`);
            expect(message).not.toMatch(new RegExp(`catalog\\.databases\\[(?!${index}\\])`));
        });

        it.each(TABLE_INDEXES)('names index %i of a list of otherwise valid tables', (index) => {
            const tables = ['table_0', 'table_1', 'table_2'];

            const message = messageThrownBy(() =>
                crawlioWithDatabases(apps.newApp(), (stack) => [
                    { name: KNOWN_DATABASE, tables: tables.map((table, position) => (position === index ? cfnParameterValue(stack) : table)) }
                ])
            );

            expectSynthTimeLiteralRejection(message, `catalog.databases[0].tables[${index}]`);
            expect(message).not.toMatch(new RegExp(`tables\\[(?!${index}\\])`));
        });
    });

    describe('dynamic references written as literal text', () => {
        describe.each(LITERAL_DYNAMIC_REFERENCES)('given $description', ({ create }) => {
            it.each(LITERAL_TEXT_INPUTS)('rejects it as $path before any other check', ({ path, construct }) => {
                const message = messageThrownBy(() => construct(apps.newApp(), create));

                expect(message).toContain(path);
                expect(message).toMatch(SYNTH_TIME_MESSAGE);
                expect(message).not.toMatch(OTHER_DEFECT_MESSAGE);
            });
        });

        describe.each(LITERAL_TEXT_INPUTS)('rejecting $path', ({ construct }) => {
            it.each(DYNAMIC_REFERENCE_GUIDANCE)('says %s', (_label, pattern) => {
                const message = messageThrownBy(() => construct(apps.newApp(), LITERAL_DYNAMIC_REFERENCES[0].create));

                expect(message).toMatch(pattern);
            });
        });

        it.each(PREFIX_AND_KEY_INPUTS)('accepts braces and the word resolve that form no dynamic reference in $path', ({ construct }) => {
            expect(() => construct(apps.newApp(), () => 'lake/{resolve}/inventory/')).not.toThrow();
        });

        it.each(CATALOG_NAME_INPUTS)('accepts the plain name resolve in $path', ({ construct }) => {
            expect(() => construct(apps.newApp(), () => 'resolve')).not.toThrow();
        });
    });

    describe('literal rules that already applied', () => {
        it('still rejects an IAM pattern character in a database naming the property', () => {
            const message = messageThrownBy(() => crawlioWithDatabases(apps.newApp(), () => [{ name: 'lake_*', tables: [KNOWN_TABLE]}]));

            expect(message).toContain('catalog.databases[0]');
            expect(message).toContain('must not contain "*"');
        });

        it('rejects an IAM pattern character in a table naming the property', () => {
            const message = messageThrownBy(() => crawlioWithDatabases(apps.newApp(), () => [{ name: KNOWN_DATABASE, tables: ['inventory_*']}]));

            expect(message).toContain('catalog.databases[0].tables[0]');
            expect(message).toContain('must not contain "*"');
        });
    });

    describe('values that stay accepted', () => {
        it('builds ARNs from pseudo-parameters in a stack without an explicit environment', () => {
            const fixture = crawlioWith(apps.newApp(), () => ({}));

            const template = serialized(fixture);

            expect(template).toContain('{"Ref":"AWS::Partition"}');
            expect(template).toContain('{"Ref":"AWS::Region"}');
            expect(template).toContain('{"Ref":"AWS::AccountId"}');
        });

        it('accepts a config bucket created in the same stack', () => {
            const fixture = crawlioWith(apps.newApp(), (stack) => ({ config: { bucket: new Bucket(stack, 'OwnConfig'), key: CONFIG_KEY }}));

            const configBucket = childOf(fixture, 'OwnConfig', Bucket);

            expect(grantedBy(fixture, 's3:GetObject')).toContain(fixture.canonical(configBucket.arnForObjects(CONFIG_KEY)));
        });

        it('accepts a data bucket created in the same stack', () => {
            const fixture = crawlioWith(apps.newApp(), (stack) => ({ dataLocations: [{ bucket: new Bucket(stack, 'OwnLake'), prefixes: [KNOWN_PREFIX]}]}));

            const lakeBucket = childOf(fixture, 'OwnLake', Bucket);

            expect(grantedBy(fixture, 's3:GetObject')).toContain(fixture.canonical(lakeBucket.arnForObjects(`${KNOWN_PREFIX}*`)));
        });

        it('accepts an archive bucket created in the same stack', () => {
            const fixture = new CrawlioFixture({}, apps.newApp(), (stack) => new CrawlioState(stack, 'State', { archiveBucket: new Bucket(stack, 'OwnArchive') }));

            expect(grantedBy(fixture, 's3:PutObject')).toContain(fixture.canonical(fixture.archiveBucket.arnForObjects('crawlio/*')));
        });

        it('accepts the archive bucket crawlio creates itself', () => {
            const fixture = new CrawlioFixture({}, apps.newApp(), (stack) => new CrawlioState(stack, 'State'));

            expect(grantedBy(fixture, 's3:PutObject')).toContain(fixture.canonical(fixture.archiveBucket.arnForObjects('crawlio/*')));
        });

        it('accepts imported buckets', () => {
            const fixture = crawlioWith(apps.newApp(), () => ({}));

            expect(grantedBy(fixture, 's3:GetObject')).toContain(fixture.canonical(fixture.lakeBucket.arnForObjects(`${KNOWN_PREFIX}*`)));
        });

        it('accepts a key created in the same stack', () => {
            const fixture = crawlioWith(apps.newApp(), (stack) => ({ dataEncryptionKeys: [new Key(stack, 'DataKey')]}));

            const dataKey = childOf(fixture, 'DataKey', Key);

            expect(grantedBy(fixture, 'kms:Decrypt')).toEqual([fixture.canonical(dataKey.keyArn)]);
        });

        it('accepts an event bus created in the same stack', () => {
            const fixture = crawlioWith(apps.newApp(), (stack) => ({ eventBuses: [new EventBus(stack, 'OwnBus')]}));

            const eventBus = childOf(fixture, 'OwnBus', EventBus);

            expect(grantedBy(fixture, 'events:PutEvents')).toEqual([fixture.canonical(eventBus.eventBusArn)]);
        });

        it('accepts a topic created in the same stack for the alarms', () => {
            const fixture = crawlioWith(apps.newApp(), (stack) => ({ alarmTopic: new Topic(stack, 'OwnTopic') }));

            const notifyingAlarms = fixture.template.findResources('AWS::CloudWatch::Alarm', { Properties: { AlarmActions: Match.anyValue() }});

            expect(Object.keys(notifyingAlarms)).toHaveLength(11);
        });

        it.each(SYNTH_TIME_INPUTS)('accepts a $description computed from CDK context at synth time', ({ build, literal }) => {
            const fixture = build(apps.newApp({ [STAGE_CONTEXT_KEY]: STAGE }));

            expect(serialized(fixture)).toContain(literal);
        });
    });
});
