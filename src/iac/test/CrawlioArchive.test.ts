import { App, Duration, RemovalPolicy, Stack } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState, CrawlioStateProps } from '../lib';
import { ARCHIVE_BUCKET_NAME, CrawlioFixture, createFixtureWithState } from './support/CrawlioFixture';
import { CRAWLIO_FUNCTIONS, INGEST_HANDLER, PLAN_TABLE_HANDLER } from './support/CrawlioFunctions';
import { CrawlioResources } from './support/CrawlioResources';
import { PolicyStatements } from './support/PolicyStatements';
import { TemplateResource } from './support/TemplateResource';
import { JsonObject, asObject, canonicalForm, listOf, sortedUnique } from './support/TemplateJson';

const S3_BUCKET = 'AWS::S3::Bucket';
const LAMBDA_FUNCTION = 'AWS::Lambda::Function';
const DEFAULT_ARCHIVE_PREFIX = 'crawlio/';
const NESTED_PREFIX = 'lake-archive/crawlio/';
const SINGLE_SEGMENT_PREFIX = 'a/';
const VALID_ARCHIVE_PREFIXES = [DEFAULT_ARCHIVE_PREFIX, NESTED_PREFIX, SINGLE_SEGMENT_PREFIX];
const INVALID_ARCHIVE_PREFIXES = [
    { description: 'empty', prefix: '', rule: /empty/i },
    { description: 'a lone slash', prefix: '/', rule: /start/i },
    { description: 'led by a slash', prefix: '/lake-archive/crawlio/', rule: /start/i },
    { description: 'led by a slash and missing its trailing slash', prefix: '/lake-archive', rule: /start|end/i },
    { description: 'missing its trailing slash', prefix: 'lake-archive', rule: /end/i },
    { description: 'nested and missing its trailing slash', prefix: 'lake-archive/crawlio', rule: /end/i }
];
const MULTI_CHARACTER_INVALID_ARCHIVE_PREFIXES = INVALID_ARCHIVE_PREFIXES.filter(({ prefix }) => prefix.length > 1);
const VALID_RETENTIONS = [
    { description: 'one day', retention: Duration.days(1), expectedDays: 1 },
    { description: 'ninety days', retention: Duration.days(90), expectedDays: 90 },
    { description: 'forty-eight hours', retention: Duration.hours(48), expectedDays: 2 }
];
const INVALID_RETENTIONS = [
    { description: 'thirty-six hours', retention: Duration.hours(36) },
    { description: 'zero days', retention: Duration.days(0) },
    { description: 'thirty minutes', retention: Duration.minutes(30) },
    { description: 'twenty-five hours', retention: Duration.hours(25) }
];
const RETENTION = Duration.days(30);
const PROTECTED_FOLDERS = ['snapshots/', 'reconcile/'];
const PROTECTED_PATHS = VALID_ARCHIVE_PREFIXES.flatMap((prefix) => PROTECTED_FOLDERS.map((folder) => ({ prefix, folder })));
const DATA_PROCESSING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'ingest' || name === 'apply_partition');

type StateCreator = (stack: Stack, props: CrawlioStateProps) => CrawlioState;

interface ArchiveBucketScenario {
    readonly name: string;
    readonly createStateIn: StateCreator;
}

interface ArchiveLayout {
    readonly name: string;
    readonly stateProps: CrawlioStateProps;
    readonly prefix: string;
}

interface SynthesizedState {
    readonly state: CrawlioState;
    readonly template: Template;
}

function suppliedBucket(stack: Stack): IBucket {
    return Bucket.fromBucketName(stack, 'SuppliedArchive', ARCHIVE_BUCKET_NAME);
}

const CREATED_ARCHIVE_BUCKET: StateCreator = (stack, props) => new CrawlioState(stack, 'State', props);
const SUPPLIED_ARCHIVE_BUCKET: StateCreator = (stack, props) =>
    new CrawlioState(stack, 'State', { ...props, archiveBucket: suppliedBucket(stack) });

const ARCHIVE_BUCKET_SCENARIOS: readonly ArchiveBucketScenario[] = [
    { name: 'an archive bucket created by the state', createStateIn: CREATED_ARCHIVE_BUCKET },
    { name: 'an archive bucket supplied by the caller', createStateIn: SUPPLIED_ARCHIVE_BUCKET }
];

const DEFAULT_LAYOUT: ArchiveLayout = { name: 'the default prefix', stateProps: {}, prefix: DEFAULT_ARCHIVE_PREFIX };
const CUSTOM_LAYOUTS: readonly ArchiveLayout[] = [
    { name: 'a nested prefix', stateProps: { archivePrefix: NESTED_PREFIX }, prefix: NESTED_PREFIX },
    { name: 'a single-segment prefix', stateProps: { archivePrefix: SINGLE_SEGMENT_PREFIX }, prefix: SINGLE_SEGMENT_PREFIX }
];
const ARCHIVE_LAYOUTS: readonly ArchiveLayout[] = [DEFAULT_LAYOUT, ...CUSTOM_LAYOUTS];

function synthesizeState(createStateIn: StateCreator, props: CrawlioStateProps = {}): SynthesizedState {
    const stack = new Stack(new App(), 'TestStack');
    const state = createStateIn(stack, props);

    return { state, template: Template.fromStack(stack) };
}

function lifecycleRulesOf(template: Template): JsonObject[] {
    const { LifecycleConfiguration: configuration } = new CrawlioResources(template).only(S3_BUCKET).properties;

    return configuration === undefined ? [] : listOf(asObject(configuration).Rules).map(asObject);
}

function rulePrefixOf(rule: JsonObject): string {
    return typeof rule.Prefix === 'string' ? rule.Prefix : '';
}

function createArchivedFixture(createStateIn: StateCreator, props: CrawlioStateProps): CrawlioFixture {
    return createFixtureWithState((stack) => createStateIn(stack, props));
}

function environmentOf(fixture: CrawlioFixture, handler: string): JsonObject {
    return fixture.resources.environmentOf(fixture.resources.functionHandledBy(handler));
}

function allowedFor(fixture: CrawlioFixture, handler: string): PolicyStatements {
    return fixture.resources.permissionsOfFunction(handler).allowed;
}

function archiveObjectsAt(fixture: CrawlioFixture, path: string): string {
    return fixture.canonical(fixture.archiveBucket.arnForObjects(path));
}

function archiveUriAt(fixture: CrawlioFixture, prefix: string): string {
    return fixture.canonical(`s3://${fixture.archiveBucket.bucketName}/${prefix}`);
}

function reconcileTableReadsOf(fixture: CrawlioFixture): PolicyStatements {
    const stateMachine = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

    return fixture.resources.statementsOf(fixture.resources.roleOf(stateMachine)).allowed.granting('s3:GetObject');
}

function archiveReferencesOf(fixture: CrawlioFixture): string[] {
    const uris = CRAWLIO_FUNCTIONS.map(({ handler }) => canonicalForm(environmentOf(fixture, handler).CRAWLIO_ARCHIVE_URI));

    return [...fixture.resources.allStatements().resources, ...uris];
}

function ingestFunctionsOf(fixture: CrawlioFixture): TemplateResource[] {
    return fixture.resources.ofType(LAMBDA_FUNCTION).filter((lambda) => lambda.properties.Handler === INGEST_HANDLER);
}

describe('archive prefix and version export retention', () => {
    describe.each(ARCHIVE_BUCKET_SCENARIOS)('CrawlioState with $name', ({ createStateIn }) => {
        describe('archive prefix', () => {
            it('defaults to crawlio/', () => {
                const { state } = synthesizeState(createStateIn);

                expect(state.archivePrefix).toBe('crawlio/');
            });

            it.each(VALID_ARCHIVE_PREFIXES)('exposes the configured prefix %s as the resolved prefix', (archivePrefix) => {
                const { state } = synthesizeState(createStateIn, { archivePrefix });

                expect(state.archivePrefix).toBe(archivePrefix);
            });

            describe.each(INVALID_ARCHIVE_PREFIXES)('when it is $description', ({ prefix, rule }) => {
                it('throws at construction', () => {
                    expect(() => synthesizeState(createStateIn, { archivePrefix: prefix })).toThrow();
                });

                it('names the archivePrefix property in the message', () => {
                    expect(() => synthesizeState(createStateIn, { archivePrefix: prefix })).toThrow(/archivePrefix/);
                });

                it('states the rule it breaks', () => {
                    expect(() => synthesizeState(createStateIn, { archivePrefix: prefix })).toThrow(rule);
                });
            });

            it.each(MULTI_CHARACTER_INVALID_ARCHIVE_PREFIXES)('names the rejected value $prefix in the message', ({ prefix }) => {
                expect(() => synthesizeState(createStateIn, { archivePrefix: prefix })).toThrow(prefix);
            });
        });
    });

    describe('CrawlioState with an archive bucket created by the state', () => {
        describe('version export retention', () => {
            describe('when omitted', () => {
                it.each(VALID_ARCHIVE_PREFIXES)('keeps every object forever under the prefix %s', (archivePrefix) => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { archivePrefix });

                    template.hasResourceProperties(S3_BUCKET, { LifecycleConfiguration: Match.absent() });
                });
            });

            describe('when set', () => {
                it('creates exactly one lifecycle rule', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: RETENTION });

                    expect(lifecycleRulesOf(template)).toHaveLength(1);
                });

                it('enables the rule', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: RETENTION });

                    expect(lifecycleRulesOf(template)).toMatchObject([{ Status: 'Enabled' }]);
                });

                it.each(VALID_RETENTIONS)(
                    'expires version exports after $expectedDays days when the retention is $description',
                    ({ retention, expectedDays }) => {
                        const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: retention });

                        expect(lifecycleRulesOf(template)).toMatchObject([{ ExpirationInDays: expectedDays }]);
                    }
                );

                it('expires noncurrent versions one day after they are replaced', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: RETENTION });

                    expect(lifecycleRulesOf(template)).toMatchObject([{ NoncurrentVersionExpiration: { NoncurrentDays: 1 }}]);
                });

                it.each(VALID_ARCHIVE_PREFIXES)('limits the rule to the versions folder under the prefix %s', (archivePrefix) => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, {
                        archivePrefix,
                        versionExportRetention: RETENTION
                    });

                    expect(lifecycleRulesOf(template)).toMatchObject([{ Prefix: `${archivePrefix}versions/` }]);
                });

                it('limits the rule to crawlio/versions/ when no prefix is configured', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: RETENTION });

                    expect(lifecycleRulesOf(template)).toMatchObject([{ Prefix: 'crawlio/versions/' }]);
                });

                it('keeps the archive bucket versioned', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: RETENTION });

                    template.hasResourceProperties(S3_BUCKET, { VersioningConfiguration: { Status: 'Enabled' }});
                });

                it('filters every rule by a non-empty prefix', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: RETENTION });

                    const rules = lifecycleRulesOf(template);

                    expect(rules).not.toHaveLength(0);
                    expect(rules.map(rulePrefixOf).filter((prefix) => prefix === '')).toEqual([]);
                });

                it.each(PROTECTED_PATHS)('never expires $folder under the prefix $prefix', ({ prefix, folder }) => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, {
                        archivePrefix: prefix,
                        versionExportRetention: RETENTION
                    });

                    const rules = lifecycleRulesOf(template);
                    const rulesReachingFolder = rules.filter((rule) => `${prefix}${folder}`.startsWith(rulePrefixOf(rule)));

                    expect(rules).not.toHaveLength(0);
                    expect(rulesReachingFolder).toEqual([]);
                });

                it('still lets the stack delete the bucket when the removal policy is DESTROY', () => {
                    const { template } = synthesizeState(CREATED_ARCHIVE_BUCKET, {
                        removalPolicy: RemovalPolicy.DESTROY,
                        acknowledgeRecoveryLoss: true,
                        versionExportRetention: RETENTION
                    });

                    template.hasResource(S3_BUCKET, { DeletionPolicy: 'Delete' });
                    expect(lifecycleRulesOf(template)).toHaveLength(1);
                });
            });

            describe.each(INVALID_RETENTIONS)('when it is $description', ({ retention }) => {
                it('throws at construction', () => {
                    expect(() => synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: retention })).toThrow();
                });

                it('names the versionExportRetention property in the message', () => {
                    expect(() => synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: retention })).toThrow(
                        /versionExportRetention/
                    );
                });

                it('says that whole days are required', () => {
                    expect(() => synthesizeState(CREATED_ARCHIVE_BUCKET, { versionExportRetention: retention })).toThrow(/days/i);
                });
            });
        });
    });

    describe('CrawlioState with an archive bucket supplied by the caller', () => {
        it.each(VALID_RETENTIONS)(
            'tells the caller to manage lifecycle on their own bucket when asked to expire version exports after $description',
            ({ retention }) => {
                expect(() => synthesizeState(SUPPLIED_ARCHIVE_BUCKET, { versionExportRetention: retention })).toThrow(
                    /manage lifecycle on your own bucket/
                );
            }
        );

        it('tells the caller to manage lifecycle on their own bucket whatever the archive prefix', () => {
            expect(() =>
                synthesizeState(SUPPLIED_ARCHIVE_BUCKET, { archivePrefix: NESTED_PREFIX, versionExportRetention: RETENTION })
            ).toThrow(/manage lifecycle on your own bucket/);
        });

        it.each(VALID_ARCHIVE_PREFIXES)('accepts the prefix %s without a retention and creates no bucket', (archivePrefix) => {
            const { template } = synthesizeState(SUPPLIED_ARCHIVE_BUCKET, { archivePrefix });

            template.resourceCountIs(S3_BUCKET, 0);
        });
    });

    describe.each(ARCHIVE_BUCKET_SCENARIOS)('Crawlio over $name', ({ createStateIn }) => {
        describe.each(ARCHIVE_LAYOUTS)('with $name', ({ stateProps, prefix }) => {
            const createFixtureForLayout = (): CrawlioFixture => createArchivedFixture(createStateIn, stateProps);

            it.each(CRAWLIO_FUNCTIONS)('archives for the $name function under the prefix of its state', ({ handler }) => {
                const fixture = createFixtureForLayout();

                const environment = environmentOf(fixture, handler);

                expect(canonicalForm(environment.CRAWLIO_ARCHIVE_URI)).toBe(archiveUriAt(fixture, prefix));
            });

            it.each(DATA_PROCESSING_FUNCTIONS)(
                'lets the $name function read the config object, the data prefixes and the archive prefix',
                ({ handler }) => {
                    const fixture = createFixtureForLayout();
                    const grants = fixture.grantsOf();

                    const readable = allowedFor(fixture, handler).granting('s3:GetObject');

                    expect(readable.resources).toEqual(
                        sortedUnique([grants.configObject, ...grants.dataObjects, archiveObjectsAt(fixture, `${prefix}*`)])
                    );
                }
            );

            it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function write only under the archive prefix', ({ handler }) => {
                const fixture = createFixtureForLayout();

                const writable = allowedFor(fixture, handler).granting('s3:PutObject');

                expect(writable.resources).toEqual([archiveObjectsAt(fixture, `${prefix}*`)]);
            });

            it('lets the plan_table function write only plan files under the reconcile folder of the archive prefix', () => {
                const fixture = createFixtureForLayout();

                const writable = allowedFor(fixture, PLAN_TABLE_HANDLER).granting('s3:PutObject');

                expect(writable.resources).toEqual([archiveObjectsAt(fixture, `${prefix}reconcile/*`)]);
            });

            it('lets ReconcileTable read only plan files under the reconcile folder of the archive prefix', () => {
                const fixture = createFixtureForLayout();

                const readable = reconcileTableReadsOf(fixture);

                expect(readable.resources).toEqual([archiveObjectsAt(fixture, `${prefix}reconcile/*`)]);
            });
        });

        describe.each(CUSTOM_LAYOUTS)('with $name', ({ stateProps }) => {
            it('references nothing under the crawlio/ prefix at the root of the archive bucket', () => {
                const fixture = createArchivedFixture(createStateIn, stateProps);
                const rootObjects = archiveObjectsAt(fixture, DEFAULT_ARCHIVE_PREFIX);
                const rootUri = archiveUriAt(fixture, DEFAULT_ARCHIVE_PREFIX);

                const rootReferences = archiveReferencesOf(fixture).filter(
                    (reference) => reference.startsWith(rootObjects) || reference.startsWith(rootUri)
                );

                expect(rootReferences).toEqual([]);
            });
        });
    });

    describe('two crawlios whose states use different archive prefixes', () => {
        function createTwinsWithDifferentPrefixes(): { fixture: CrawlioFixture; secondState: CrawlioState } {
            const fixture = createArchivedFixture(SUPPLIED_ARCHIVE_BUCKET, { archivePrefix: NESTED_PREFIX });
            const secondState = new CrawlioState(fixture.stack, 'SecondState', { archivePrefix: SINGLE_SEGMENT_PREFIX });
            fixture.addCrawlio('Second', { state: secondState });

            return { fixture, secondState };
        }

        it('archives each crawlio under the prefix of its own state', () => {
            const { fixture, secondState } = createTwinsWithDifferentPrefixes();

            const archiveUris = ingestFunctionsOf(fixture).map((lambda) =>
                canonicalForm(fixture.resources.environmentOf(lambda).CRAWLIO_ARCHIVE_URI)
            );

            expect(archiveUris.sort()).toEqual(
                [
                    archiveUriAt(fixture, NESTED_PREFIX),
                    fixture.canonical(`s3://${secondState.archiveBucket.bucketName}/${SINGLE_SEGMENT_PREFIX}`)
                ].sort()
            );
        });

        it('lets each ingest function write only under the prefix of its own state', () => {
            const { fixture, secondState } = createTwinsWithDifferentPrefixes();

            const writableByIngest = ingestFunctionsOf(fixture).flatMap(
                (lambda) =>
                    fixture.resources.permissionsOf(fixture.resources.roleOf(lambda)).allowed.granting('s3:PutObject').resources
            );

            expect(sortedUnique(writableByIngest)).toEqual(
                sortedUnique([
                    archiveObjectsAt(fixture, `${NESTED_PREFIX}*`),
                    fixture.canonical(secondState.archiveBucket.arnForObjects(`${SINGLE_SEGMENT_PREFIX}*`))
                ])
            );
        });
    });
});
