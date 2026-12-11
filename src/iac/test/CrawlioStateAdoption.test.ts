import { App, Aws, Duration, Fn, Lazy, RemovalPolicy, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ITable } from 'aws-cdk-lib/aws-dynamodb';
import { IGrantable, Role, ServicePrincipal } from 'aws-cdk-lib/aws-iam';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioExistingTables, CrawlioState, CrawlioStateProps } from '../lib';
import { ADOPTED, adoptedFixture, OBJECTS_TABLE_NAME, STATE_TABLE_NAME, tableArn } from './support/AdoptedTables';
import { cfnParameterValue, withoutEncodedTokens } from './support/AuthorizationScenarios';
import { CrawlioFixture } from './support/CrawlioFixture';
import { CRAWLIO_FUNCTIONS, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER } from './support/CrawlioFunctions';
import { CrawlioResources } from './support/CrawlioResources';
import { ScratchApps } from './support/ScratchApps';
import { JsonValue, asObject, canonicalForm, listOf, sortedUnique } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

interface AdoptingState {
    readonly stack: Stack;
    readonly state: CrawlioState;
}

interface TableUnderTest {
    readonly name: string;
    readonly tableName: string;
    readonly tableOf: (state: CrawlioState) => ITable;
}

interface TableGrant {
    readonly name: string;
    readonly action: string;
    readonly grant: (table: ITable, grantee: IGrantable) => void;
}

interface TableNameInput {
    readonly path: string;
    readonly adopt: (tableName: string) => CrawlioExistingTables;
}

interface UnresolvedValue {
    readonly description: string;
    readonly create: (stack: Stack) => string;
}

interface ConflictingProp {
    readonly prop: string;
    readonly props: CrawlioStateProps;
}

const DYNAMODB_TABLE = 'AWS::DynamoDB::Table';
const S3_BUCKET = 'AWS::S3::Bucket';
const S3_BUCKET_POLICY = 'AWS::S3::BucketPolicy';
const S3_AUTO_DELETE_OBJECTS = 'Custom::S3AutoDeleteObjects';
const ALARM_TYPE = 'AWS::CloudWatch::Alarm';
const PUBLISHING_AGE_METRIC = 'OldestPublishingReceiptAgeSeconds';
const SYNTH_TIME_MESSAGE = /synth time/i;
const TOKEN_MESSAGE = /token/i;

const TABLES: readonly TableUnderTest[] = [
    { name: 'state', tableName: STATE_TABLE_NAME, tableOf: ({ stateTable }) => stateTable },
    { name: 'objects', tableName: OBJECTS_TABLE_NAME, tableOf: ({ objectsTable }) => objectsTable }
];

const TABLE_GRANTS: readonly TableGrant[] = [
    { name: 'read and write', action: 'dynamodb:PutItem', grant: (table, grantee) => table.grantReadWriteData(grantee) },
    { name: 'read', action: 'dynamodb:Query', grant: (table, grantee) => table.grantReadData(grantee) },
    { name: 'write', action: 'dynamodb:BatchWriteItem', grant: (table, grantee) => table.grantWriteData(grantee) }
];

const TABLE_NAME_INPUTS: readonly TableNameInput[] = [
    { path: 'existingTables.stateTableName', adopt: (stateTableName) => ({ stateTableName, objectsTableName: OBJECTS_TABLE_NAME }) },
    { path: 'existingTables.objectsTableName', adopt: (objectsTableName) => ({ stateTableName: STATE_TABLE_NAME, objectsTableName }) }
];

const VALID_TABLE_NAMES: readonly (readonly [string, string])[] = [
    ['three characters', 'abc'],
    ['255 characters', 'a'.repeat(255)],
    ['mixed case with an underscore, a dot and a hyphen', 'Example_State.v2-restored'],
    ['digits with every separator', '2026.12-09_restore'],
    ['letters around a dot', 'a.b']
];

const INVALID_TABLE_NAMES: readonly (readonly [string, string])[] = [
    ['empty', ''],
    ['one character', 'a'],
    ['two characters', 'ab'],
    ['256 characters', 'a'.repeat(256)],
    ['a space', 'example state'],
    ['a slash', 'example/state'],
    ['an asterisk', 'example*state'],
    ['a colon', 'example:state'],
    ['a comma', 'example,state'],
    ['a dollar sign', 'example$state'],
    ['a line feed', 'example\nstate'],
    ['a non-ASCII letter', 'état-restauré']
];

const UNRESOLVED_VALUES: readonly UnresolvedValue[] = [
    { description: 'a CfnParameter value', create: cfnParameterValue },
    { description: 'a lazy string', create: () => Lazy.string({ produce: () => 'example-state' }) },
    { description: 'an Fn.join over a pseudo-parameter', create: () => Fn.join('-', ['example', Aws.ACCOUNT_ID]) },
    { description: 'a template literal over a pseudo-parameter', create: () => `example-${Aws.REGION}` },
    { description: 'an imported export', create: () => Fn.importValue('ExportedTableName') },
    { description: 'an Fn.sub substitution', create: () => Fn.sub('example-${AWS::AccountId}') },
    { description: 'a resource attribute', create: (stack) => new Bucket(stack, 'Unresolved').bucketName }
];

const LITERAL_DYNAMIC_REFERENCES: readonly UnresolvedValue[] = [
    { description: 'an SSM dynamic reference as the whole value', create: () => '{{resolve:ssm:/example/state-table}}' },
    { description: 'a Secrets Manager dynamic reference as the whole value', create: () => '{{resolve:secretsmanager:example-secret}}' },
    { description: 'an SSM dynamic reference inside a longer literal', create: () => 'example-{{resolve:ssm:/example/stage}}-restored' }
];

const GUIDANCE: readonly (readonly [string, RegExp])[] = [
    ['that the value must be a literal known at synth time', SYNTH_TIME_MESSAGE],
    ['that the value is an unresolved token', TOKEN_MESSAGE],
    ['that a CfnParameter cannot be used', /CfnParameter/],
    ['that props or CDK context can supply it', /context/]
];

const DYNAMIC_REFERENCE_GUIDANCE = GUIDANCE.filter(([, pattern]) => pattern !== TOKEN_MESSAGE);

const CONFLICTING_PROPS: readonly ConflictingProp[] = [
    { prop: 'pointInTimeRecovery', props: { pointInTimeRecovery: true }},
    { prop: 'pointInTimeRecovery', props: { pointInTimeRecovery: false }},
    { prop: 'deletionProtection', props: { deletionProtection: true }},
    { prop: 'deletionProtection', props: { deletionProtection: false }},
    { prop: 'acknowledgeRecoveryLoss', props: { acknowledgeRecoveryLoss: true }}
];

const DATA_PROCESSING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'ingest' || name === 'apply_partition');

function tableAndIndexes(tableName: string): string[] {
    return sortedUnique([tableArn(tableName), `${tableArn(tableName)}/index/*`]);
}

function dynamoResourcesOf(fixture: CrawlioFixture, handler: string): string[] {
    return fixture.resources.permissionsOfFunction(handler).allowed.servicing('dynamodb').resources;
}

function publishingAgeAlarmDimensions(fixture: CrawlioFixture): JsonValue[] {
    const alarms = fixture.resources
        .ofType(ALARM_TYPE)
        .filter(({ properties }) => properties.Namespace === 'Crawlio' && properties.MetricName === PUBLISHING_AGE_METRIC);
    expect(alarms).toHaveLength(1);

    return listOf(alarms[0].properties.Dimensions);
}

function expectSynthTimeLiteralRejection(message: string, path: string): void {
    const prose = withoutEncodedTokens(message);

    expect(message).toContain(path);
    expect(prose).toMatch(SYNTH_TIME_MESSAGE);
    expect(prose).toMatch(TOKEN_MESSAGE);
}

describe('CrawlioState adopting existing tables', () => {
    let apps: ScratchApps;

    beforeAll(() => {
        apps = ScratchApps.create('crawlioStateAdoption');
    });

    afterAll(() => {
        apps.remove();
    });

    function adoptWith(props: (stack: Stack) => CrawlioStateProps, app: App = apps.newApp()): AdoptingState {
        const stack = new Stack(app, 'TestStack');

        return { stack, state: new CrawlioState(stack, 'State', props(stack)) };
    }

    function adopt(props: CrawlioStateProps = {}): AdoptingState {
        return adoptWith(() => ({ ...props, existingTables: ADOPTED }));
    }

    function adoptOverSuppliedArchive(props: CrawlioStateProps = {}): AdoptingState {
        return adoptWith((stack) => ({
            ...props,
            archiveBucket: Bucket.fromBucketName(stack, 'ExistingArchive', 'example-archive'),
            existingTables: ADOPTED
        }));
    }

    function synthesizeAdopting(props: CrawlioStateProps = {}): Template {
        return Template.fromStack(adopt(props).stack);
    }

    function synthesizeCreating(props: CrawlioStateProps = {}): Template {
        const stack = new Stack(apps.newApp(), 'TestStack');
        new CrawlioState(stack, 'State', props);

        return Template.fromStack(stack);
    }

    function bucketPoliciesOf(template: Template): unknown[] {
        return Object.values(template.findResources(S3_BUCKET)).map(({ DeletionPolicy, UpdateReplacePolicy }) => [
            DeletionPolicy,
            UpdateReplacePolicy
        ]);
    }

    describe('the tables', () => {
        it('creates no dynamodb table', () => {
            synthesizeAdopting().resourceCountIs(DYNAMODB_TABLE, 0);
        });

        it('creates no dynamodb table next to a supplied archive bucket either', () => {
            Template.fromStack(adoptOverSuppliedArchive().stack).resourceCountIs(DYNAMODB_TABLE, 0);
        });

        it.each(TABLES)('exposes the given name as the name of the $name table', ({ tableName, tableOf }) => {
            const { stack, state } = adopt();

            expect(stack.resolve(tableOf(state).tableName)).toBe(tableName);
        });

        it.each(TABLES)('exposes an arn in the stack partition, region and account for the $name table', ({ tableName, tableOf }) => {
            const { stack, state } = adopt();

            expect(canonicalForm(stack.resolve(tableOf(state).tableArn))).toBe(tableArn(tableName));
        });

        it.each(VALID_TABLE_NAMES)('adopts a state table name of %s', (_description, name) => {
            const { stack, state } = adoptWith(() => ({ existingTables: { stateTableName: name, objectsTableName: OBJECTS_TABLE_NAME }}));

            expect(stack.resolve(state.stateTable.tableName)).toBe(name);
        });

        it.each(VALID_TABLE_NAMES)('adopts an objects table name of %s', (_description, name) => {
            const { stack, state } = adoptWith(() => ({ existingTables: { stateTableName: STATE_TABLE_NAME, objectsTableName: name }}));

            expect(stack.resolve(state.objectsTable.tableName)).toBe(name);
        });

        it('treats table names as case sensitive', () => {
            const { stack, state } = adoptWith(() => ({ existingTables: { stateTableName: 'Example-Tables', objectsTableName: 'example-tables' }}));

            expect([stack.resolve(state.stateTable.tableName), stack.resolve(state.objectsTable.tableName)]).toEqual([
                'Example-Tables',
                'example-tables'
            ]);
        });
    });

    describe('data access grants made on the adopted tables', () => {
        describe.each(TABLES)('on the $name table', ({ tableName, tableOf }) => {
            it.each(TABLE_GRANTS)('scope $name access to the table and its indexes', ({ action, grant }) => {
                const { stack, state } = adopt();
                grant(tableOf(state), new Role(stack, 'Grantee', { assumedBy: new ServicePrincipal('lambda.amazonaws.com') }));

                const granted = new CrawlioResources(Template.fromStack(stack)).allStatements().granting(action);

                expect(granted.resources).toEqual(tableAndIndexes(tableName));
            });
        });
    });

    describe('the archive bucket', () => {
        it('is created as it is without adoption', () => {
            const adopting = Object.values(synthesizeAdopting().findResources(S3_BUCKET));
            const creating = Object.values(synthesizeCreating().findResources(S3_BUCKET));

            expect(adopting).toHaveLength(1);
            expect(adopting).toEqual(creating);
        });

        it('comes with its bucket policy', () => {
            synthesizeAdopting().resourceCountIs(S3_BUCKET_POLICY, 1);
        });

        it('is retained by default', () => {
            expect(bucketPoliciesOf(synthesizeAdopting())).toEqual([['Retain', 'Retain']]);
        });

        it('is retained when the removal policy says RETAIN', () => {
            expect(bucketPoliciesOf(synthesizeAdopting({ removalPolicy: RemovalPolicy.RETAIN }))).toEqual([['Retain', 'Retain']]);
        });

        it('is deleted with the stack when the removal policy says DESTROY, without any acknowledgement', () => {
            const template = synthesizeAdopting({ removalPolicy: RemovalPolicy.DESTROY });

            expect(bucketPoliciesOf(template)).toEqual([['Delete', 'Delete']]);
            template.resourceCountIs(DYNAMODB_TABLE, 0);
            template.resourceCountIs(S3_AUTO_DELETE_OBJECTS, 0);
        });

        it('is not created when the caller supplies one', () => {
            const { stack, state } = adoptOverSuppliedArchive();

            Template.fromStack(stack).resourceCountIs(S3_BUCKET, 0);
            expect(state.archiveBucket.bucketName).toBe('example-archive');
        });

        it('expires version exports when a retention is given', () => {
            const template = synthesizeAdopting({ versionExportRetention: Duration.days(30) });

            const [bucket] = new CrawlioResources(template).ofType(S3_BUCKET);

            expect(listOf(asObject(bucket.properties.LifecycleConfiguration).Rules)).toMatchObject([{ ExpirationInDays: 30 }]);
        });

        it('still refuses a retention for a supplied bucket', () => {
            expect(() => adoptOverSuppliedArchive({ versionExportRetention: Duration.days(30) })).toThrow(/manage lifecycle on your own bucket/);
        });

        it('keeps the archive prefix', () => {
            expect(adopt({ archivePrefix: 'lake-archive/crawlio/' }).state.archivePrefix).toBe('lake-archive/crawlio/');
        });
    });

    describe('table names', () => {
        describe.each(TABLE_NAME_INPUTS)('as $path', ({ path, adopt: namesWith }) => {
            it.each(INVALID_TABLE_NAMES)('rejects a name with %s naming the path and the value', (_reason, value) => {
                const message = messageThrownBy(() => adoptWith(() => ({ existingTables: namesWith(value) })));

                expect(message).toContain(path);
                expect(message).toContain(value);
            });

            it.each(UNRESOLVED_VALUES)('rejects $description', ({ create }) => {
                const message = messageThrownBy(() => adoptWith((stack) => ({ existingTables: namesWith(create(stack)) })));

                expectSynthTimeLiteralRejection(message, path);
            });

            it.each(GUIDANCE)('says %s', (_label, pattern) => {
                const message = messageThrownBy(() => adoptWith((stack) => ({ existingTables: namesWith(cfnParameterValue(stack)) })));

                expect(withoutEncodedTokens(message)).toMatch(pattern);
            });

            describe.each(LITERAL_DYNAMIC_REFERENCES)('given $description', ({ create }) => {
                it('rejects it before any naming check', () => {
                    const message = messageThrownBy(() => adoptWith((stack) => ({ existingTables: namesWith(create(stack)) })));

                    expect(message).toContain(path);
                    expect(message).toMatch(SYNTH_TIME_MESSAGE);
                });

                it.each(DYNAMIC_REFERENCE_GUIDANCE)('says %s', (_label, pattern) => {
                    const message = messageThrownBy(() => adoptWith((stack) => ({ existingTables: namesWith(create(stack)) })));

                    expect(message).toMatch(pattern);
                });
            });
        });

        it('rejects one name for both tables naming both props', () => {
            const message = messageThrownBy(() => adoptWith(() => ({ existingTables: { stateTableName: 'example-tables', objectsTableName: 'example-tables' }})));

            expect(message).toContain('stateTableName');
            expect(message).toContain('objectsTableName');
        });
    });

    describe('protections of the adopted tables', () => {
        describe.each(CONFLICTING_PROPS)('combined with $props', ({ prop, props }) => {
            it('is rejected naming the conflicting prop', () => {
                expect(messageThrownBy(() => adopt(props))).toContain(prop);
            });

            it('says to re-enable protections on the restored tables', () => {
                const message = messageThrownBy(() => adopt(props));

                expect(message).toMatch(/re-enable/i);
                expect(message).toMatch(/restored tables/i);
            });

            it('says a restore carries over neither TTL, PITR nor deletion protection', () => {
                const message = messageThrownBy(() => adopt(props));

                expect(message).toMatch(/restore/i);
                expect(message).toContain('TTL');
                expect(message).toMatch(/PITR|point-in-time recovery/i);
                expect(message).toMatch(/deletion protection/i);
            });

            it('is rejected next to a supplied archive bucket too', () => {
                expect(messageThrownBy(() => adoptOverSuppliedArchive(props))).toContain(prop);
            });
        });
    });

    describe('a crawlio built on the adopted tables', () => {
        it('creates no dynamodb table', () => {
            adoptedFixture().template.resourceCountIs(DYNAMODB_TABLE, 0);
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function the adopted table names', ({ handler }) => {
            const { resources } = adoptedFixture();

            expect(resources.environmentOf(resources.functionHandledBy(handler))).toMatchObject({
                CRAWLIO_STATE_TABLE: STATE_TABLE_NAME,
                CRAWLIO_OBJECTS_TABLE: OBJECTS_TABLE_NAME
            });
        });

        it('watches the adopted objects table for old publishing receipts', () => {
            expect(publishingAgeAlarmDimensions(adoptedFixture())).toEqual([{ Name: 'ObjectsTable', Value: OBJECTS_TABLE_NAME }]);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function use both adopted tables and the state table indexes', ({ handler }) => {
            const expected = sortedUnique([...tableAndIndexes(STATE_TABLE_NAME), tableArn(OBJECTS_TABLE_NAME)]);

            expect(dynamoResourcesOf(adoptedFixture(), handler)).toEqual(expected);
        });

        it('lets the plan_table function get items of the adopted state table only, without its indexes', () => {
            expect(dynamoResourcesOf(adoptedFixture(), PLAN_TABLE_HANDLER)).toEqual([tableArn(STATE_TABLE_NAME)]);
        });

        it('lets the list_tables function use no dynamodb table', () => {
            expect(dynamoResourcesOf(adoptedFixture(), LIST_TABLES_HANDLER)).toEqual([]);
        });

        it('grants nothing on any dynamodb table but the adopted ones', () => {
            const permitted = [...tableAndIndexes(STATE_TABLE_NAME), ...tableAndIndexes(OBJECTS_TABLE_NAME)];

            const granted = adoptedFixture().resources.allStatements().allowed.servicing('dynamodb').resources;

            expect(granted.filter((resource) => !permitted.includes(resource))).toEqual([]);
        });
    });
});
