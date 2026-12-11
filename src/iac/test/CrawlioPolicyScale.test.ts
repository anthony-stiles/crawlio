import { App, Stack } from 'aws-cdk-lib';
import { EventBus, IEventBus } from 'aws-cdk-lib/aws-events';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { readFileSync } from 'fs';
import { join } from 'path';
import { BucketListings } from './support/BucketListings';
import { GLUE_DENIED_ACTIONS, GLUE_READ_ACTIONS, GLUE_WRITE_ACTIONS } from './support/CrawlioContract';
import { CrawlioFixture, createFixture } from './support/CrawlioFixture';
import { CRAWLIO_FUNCTIONS, INGEST_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, SUMMARIZE_RUN_HANDLER } from './support/CrawlioFunctions';
import { CrawlioTestProps } from './support/CrawlioTestProps';
import { GlueAllowances } from './support/GlueAllowances';
import { glueTableArn } from './support/GlueArns';
import { catalogOf, countFromOne, databaseNamesOf } from './support/GlueCatalogs';
import { resolveWorstCase, worstCaseSizeOf } from './support/PolicyDocumentSize';
import { PolicyLimits } from './support/PolicyLimits';
import { RuntimeRoles } from './support/RuntimeRoles';
import { asObject, JsonObject, JsonValue, sortedUnique } from './support/TemplateJson';

interface AppScenario {
    readonly name: string;
    createApp(): App;
}

const SYNTHESIS_TIMEOUT_MS = 60_000;
const DATABASE_COUNT = 140;
const EXCLUSIVE_DATABASE_COUNT = 2;
const TABLES_PER_DATABASE = 2;
const LISTED_DATABASE_COUNT = DATABASE_COUNT - EXCLUSIVE_DATABASE_COUNT;
const GLUE_RESOURCE_COUNT = 1 + LISTED_DATABASE_COUNT * (1 + TABLES_PER_DATABASE) + EXCLUSIVE_DATABASE_COUNT * 2;
const PREFIXES_PER_BUCKET = 5;
const DATA_BUCKET_NAMES = [
    'example-prod-datalake-raw-landing',
    'example-prod-datalake-curated-zone',
    'example-prod-datalake-conformed-zone',
    'example-prod-datalake-sandbox-zone',
    'example-prod-datalake-reporting-zone'
];
const EVENT_BUS_NAMES = ['crawlio-scale-events', 'crawlio-scale-audit-events', 'default'];
const DATA_ENCRYPTION_KEY_ARNS = [
    'arn:aws:kms:us-east-1:123456789012:key/mrk-0f3a9c1b7d2e4a5f8b6c9d0e1f2a3b4c',
    'arn:aws:kms:us-east-1:123456789012:key/mrk-a1b2c3d4e5f60718293a4b5c6d7e8f90',
    'arn:aws:kms:us-east-1:123456789012:key/mrk-91827364a5b6c7d8e9f0a1b2c3d4e5f6'
];
const CONFIG_OBJECT_COUNT = 1;
const ARCHIVE_OBJECT_COUNT = 1;
const INGEST_GRANT_COUNTS: readonly (readonly [string, number])[] = [
    ['glue:GetTable', GLUE_RESOURCE_COUNT],
    ['glue:CreateTable', GLUE_RESOURCE_COUNT],
    ['s3:ListBucket', DATA_BUCKET_NAMES.length],
    ['s3:GetObject', DATA_BUCKET_NAMES.length * PREFIXES_PER_BUCKET + CONFIG_OBJECT_COUNT + ARCHIVE_OBJECT_COUNT],
    ['s3:GetObjectVersion', DATA_BUCKET_NAMES.length * PREFIXES_PER_BUCKET],
    ['kms:Decrypt', DATA_ENCRYPTION_KEY_ARNS.length],
    ['events:PutEvents', EVENT_BUS_NAMES.length]
];
const GLUE_ACTIONS = [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS];
const SOURCE_LISTING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name !== 'list_tables');

const PLAIN_APP: AppScenario = { name: 'a plain app', createApp: () => new App() };
const APP_WITH_CDK_JSON_CONTEXT: AppScenario = { name: 'an app with the cdk.json context', createApp: () => new App({ context: cdkJsonContext() }) };

const synthesizedFixtures = new Map<AppScenario, CrawlioFixture>();

function cdkJsonContext(): JsonObject {
    const cdkJson = JSON.parse(readFileSync(join(__dirname, '..', 'cdk.json'), 'utf8')) as JsonValue;

    return asObject(asObject(cdkJson).context);
}

function twoDigits(number: number): string {
    return String(number).padStart(2, '0');
}

function scalePrefixes(bucketNumber: number): string[] {
    return countFromOne(PREFIXES_PER_BUCKET).map((tableNumber) => `warehouse/domain_${twoDigits(bucketNumber)}/table_${twoDigits(tableNumber)}/`);
}

function importEventBuses(stack: Stack): IEventBus[] {
    return EVENT_BUS_NAMES.map((name, index) => EventBus.fromEventBusName(stack, `EventBus${index}`, name));
}

function importDataEncryptionKeys(stack: Stack): IKey[] {
    return DATA_ENCRYPTION_KEY_ARNS.map((arn, index) => Key.fromKeyArn(stack, `DataKey${index}`, arn));
}

function scaleProps(stack: Stack): Partial<CrawlioTestProps> {
    return {
        dataLocations: DATA_BUCKET_NAMES.map((name, index) => ({
            bucket: Bucket.fromBucketName(stack, `DataBucket${index}`, name),
            prefixes: scalePrefixes(index + 1)
        })),
        catalog: { databases: catalogOf(DATABASE_COUNT, TABLES_PER_DATABASE, EXCLUSIVE_DATABASE_COUNT) },
        eventBuses: importEventBuses(stack),
        dataEncryptionKeys: importDataEncryptionKeys(stack)
    };
}

function scaleFixtureOf(scenario: AppScenario): CrawlioFixture {
    const fixture = synthesizedFixtures.get(scenario) ?? createFixture(scaleProps, scenario.createApp());
    synthesizedFixtures.set(scenario, fixture);

    return fixture;
}

describe.each([PLAIN_APP, APP_WITH_CDK_JSON_CONTEXT])('IAM limits at scale in $name', (scenario) => {
    let fixture: CrawlioFixture;
    let limits: PolicyLimits;

    beforeAll(() => {
        fixture = scaleFixtureOf(scenario);
        limits = new PolicyLimits(fixture.resources);
    }, SYNTHESIS_TIMEOUT_MS);

    it('keeps every managed policy, the inline policies and the managed policy count of every role within the limits', () => {
        expect(limits.violations).toEqual([]);
    });

    it('attaches no more than ten managed policies to any role', () => {
        expect(limits.largestManagedPolicyCount).toBeLessThanOrEqual(10);
    });

    it.each(CRAWLIO_FUNCTIONS)('keeps the full permission set of the $name function', ({ name, handler }) => {
        const allowed = fixture.resources.permissionsOfFunction(handler).allowed;

        expect(allowed.resourcesByAction).toEqual(fixture.grantsOf().allowedFor(name));
    });

    it('allows Glue actions on a wildcard only for the tables of the exclusive databases', () => {
        const exclusiveTables = databaseNamesOf(DATABASE_COUNT)
            .slice(LISTED_DATABASE_COUNT)
            .map((database) => glueTableArn(database, '*'));

        expect(GlueAllowances.inTemplate(fixture.resources).wildcardResources).toEqual(sortedUnique(exclusiveTables));
    });

    it('allows no Glue action on a table of a listed database that is not listed', () => {
        const [firstDatabase] = databaseNamesOf(DATABASE_COUNT);

        expect(GlueAllowances.inTemplate(fixture.resources).isAllowedOn(glueTableArn(firstDatabase, 'unlisted_table'))).toBe(false);
    });

    it.each(CRAWLIO_FUNCTIONS)('keeps the glue deletion denial on the role of the $name function', ({ handler }) => {
        const denied = fixture.resources.permissionsOfFunction(handler).denied;

        expect(denied.actions).toEqual(sortedUnique(GLUE_DENIED_ACTIONS));
        expect(denied.resources).toEqual(['*']);
    });

    it.each(GLUE_ACTIONS)('lets the ingest function use %s on the catalog and every database and table', (action) => {
        const permitted = fixture.resources.permissionsOfFunction(INGEST_HANDLER).allowed.resourcesByAction[action];

        expect(permitted).toHaveLength(GLUE_RESOURCE_COUNT);
        expect(permitted).toEqual(sortedUnique(fixture.grantsOf().glueResources));
    });

    it.each(INGEST_GRANT_COUNTS)('lets the ingest function use %s on %i resources', (action, resourceCount) => {
        const permitted = fixture.resources.permissionsOfFunction(INGEST_HANDLER).allowed.resourcesByAction[action];

        expect(permitted).toHaveLength(resourceCount);
    });

    it.each(CRAWLIO_FUNCTIONS)('lets the $name function read object versions only where it reads data objects', ({ name, handler }) => {
        const versionReadable = fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:GetObjectVersion');

        const expectedCount = name === 'ingest' || name === 'apply_partition' ? DATA_BUCKET_NAMES.length * PREFIXES_PER_BUCKET : 0;

        expect(versionReadable.resources).toHaveLength(expectedCount);
    });

    it('lets the plan_table function only read the catalog on every database and table', () => {
        const { resourcesByAction } = fixture.resources.permissionsOfFunction(PLAN_TABLE_HANDLER).allowed;

        expect(Object.keys(resourcesByAction).filter((action) => action.startsWith('glue:')).sort()).toEqual([...GLUE_READ_ACTIONS].sort());
        expect(resourcesByAction['glue:GetPartitions']).toHaveLength(GLUE_RESOURCE_COUNT);
    });

    it('lets no runtime role delete an item of a DynamoDB table', () => {
        expect(new RuntimeRoles(fixture.resources).namesAllowing('dynamodb:DeleteItem')).toEqual([]);
    });

    it.each(SOURCE_LISTING_FUNCTIONS)('lets the $name function list every data bucket under exactly its prefixes and their wildcard forms', ({ handler }) => {
        const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

        expect(Object.keys(listings.prefixesByBucket)).toHaveLength(DATA_BUCKET_NAMES.length);
        expect(listings.prefixesByBucket).toEqual(fixture.grantsOf().listedPrefixesByBucket);
    });

    it.each(SOURCE_LISTING_FUNCTIONS)('lists each data bucket of the $name function as one bucket ARN with every prefix value once', ({ handler }) => {
        const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

        expect(listings.notOnExactlyOneBucketArn).toEqual([]);
        expect(listings.repeatedPrefixValues).toEqual([]);
    });

    it('conditions every ListBucket allow in the template on a StringLike s3:prefix that is never a bare wildcard', () => {
        const listings = BucketListings.of(fixture.resources.allStatements());

        expect(listings.size).toBeGreaterThan(0);
        expect(listings.withoutPrefixCondition).toEqual([]);
        expect(listings.withBareWildcardPrefix).toEqual([]);
        expect(listings.notOnExactlyOneBucketArn).toEqual([]);
    });

    it.each([LIST_TABLES_HANDLER, SUMMARIZE_RUN_HANDLER])('lets the %s function list no bucket', (handler) => {
        expect(BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed).size).toBe(0);
    });
});

describe('IAM limits at scale in a plain app', () => {
    it('splits the policy of the ingest role into overflow managed policies', () => {
        const { overflowPolicies } = scaleFixtureOf(PLAIN_APP).resources.permissionsOfFunction(INGEST_HANDLER);

        expect(overflowPolicies.length).toBeGreaterThanOrEqual(1);
    }, SYNTHESIS_TIMEOUT_MS);
});

describe('worst case policy size', () => {
    it.each([
        ['AWS::Partition', 'aws-us-gov'],
        ['AWS::Region', 'ap-southeast-4'],
        ['AWS::AccountId', '123456789012'],
        ['AWS::URLSuffix', 'amazonaws.com']
    ])('resolves a reference to %s as %s', (pseudoParameter, expected) => {
        expect(resolveWorstCase({ Ref: pseudoParameter })).toBe(expected);
    });

    it('resolves a reference to a resource as 64 characters', () => {
        expect(resolveWorstCase({ Ref: 'ExampleQueue' })).toHaveLength(64);
    });

    it('resolves an attribute of a resource as 128 characters', () => {
        expect(resolveWorstCase({ 'Fn::GetAtt': ['ExampleQueue', 'Arn']})).toHaveLength(128);
    });

    it('joins the resolved parts with the delimiter', () => {
        const joined = { 'Fn::Join': [':', ['arn', { Ref: 'AWS::Partition' }, 'glue', { Ref: 'AWS::Region' }]]};

        expect(resolveWorstCase(joined)).toBe('arn:aws-us-gov:glue:ap-southeast-4');
    });

    it('resolves intrinsics nested in lists and objects', () => {
        const document = { Statement: [{ Resource: [{ 'Fn::Join': ['', ['arn:', { Ref: 'AWS::Partition' }]]}]}]};

        expect(resolveWorstCase(document)).toEqual({ Statement: [{ Resource: ['arn:aws-us-gov']}]});
    });

    it('measures the compact JSON of the resolved document', () => {
        const document = { Effect: 'Allow', Action: ['s3:GetObject'], Resource: { Ref: 'AWS::AccountId' }};

        expect(worstCaseSizeOf(document)).toBe('{"Effect":"Allow","Action":["s3:GetObject"],"Resource":"123456789012"}'.length);
    });

    it('selects an element of a split string', () => {
        const selected = { 'Fn::Select': [1, { 'Fn::Split': [':', 'first:second:third']}]};

        expect(resolveWorstCase(selected)).toBe('second');
    });

    it('selects a segment of a split resource reference as 64 characters', () => {
        const selected = { 'Fn::Select': [6, { 'Fn::Split': [':', { Ref: 'ExampleStateMachine' }]}]};

        expect(resolveWorstCase(selected)).toHaveLength(64);
    });

    it.each([
        ['an unsupported function', { 'Fn::Sub': 'arn:${AWS::Partition}:s3:::bucket' }],
        ['an unsupported pseudo parameter', { Ref: 'AWS::StackName' }]
    ])('fails loudly on %s', (_description, intrinsic) => {
        expect(() => worstCaseSizeOf(intrinsic)).toThrow();
    });
});
