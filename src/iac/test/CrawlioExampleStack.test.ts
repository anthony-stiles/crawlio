import { App, ArnFormat, Stack, StackProps } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { EventBus } from 'aws-cdk-lib/aws-events';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CloudAssembly, CloudFormationStackArtifact, UNKNOWN_ACCOUNT, UNKNOWN_REGION } from 'aws-cdk-lib/cx-api';
import { execFileSync } from 'child_process';
import { rmSync } from 'fs';
import { basename, dirname, join, sep } from 'path';
import { CrawlioExampleStack } from '../lib/CrawlioExampleStack';
import {
    GLUE_DENIED_ACTIONS,
    GLUE_READ_ACTIONS,
    GLUE_WRITE_ACTIONS,
    INGEST_QUEUE_CONSUME_ACTIONS,
    NEVER_GRANTED_ACTIONS,
    RUNTIME_ENVIRONMENT_VARIABLES,
    STATE_READ_ACTIONS,
    STATE_READ_WRITE_ACTIONS
} from './support/CrawlioContract';
import { CrawlioResources } from './support/CrawlioResources';
import { GlueAllowances } from './support/GlueAllowances';
import { glueTableArn } from './support/GlueArns';
import { BUNDLING_SKIPPED_CONTEXT, sourcePathOfFileAsset } from './support/LambdaAssetSynthesis';
import { RolePermissions } from './support/RolePermissions';
import { ScratchDirectory } from './support/ScratchDirectory';
import { canonicalForm, sortedUnique } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';
import {
    CRAWLIO_PROJECT_FILE,
    CRAWLIO_SOURCE_DIRECTORY,
    INFRASTRUCTURE_FILE,
    ROOT_PROJECT_FILE,
    UV_LOCK_FILE,
    UvWorkspaceFixture
} from './support/UvWorkspaceFixture';

type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };

interface PolicyStatement {
    readonly Effect: 'Allow' | 'Deny';
    readonly Action: string | string[];
    readonly Resource: JsonValue;
    readonly Principal?: JsonValue;
    readonly Condition?: { readonly [operator: string]: { readonly [key: string]: JsonValue }};
}

interface LambdaFunctionProperties {
    readonly Handler: string;
    readonly Code: { readonly S3Key: string };
}

interface ScheduleRuleProperties {
    readonly ScheduleExpression: string;
    readonly Targets: { readonly Arn: JsonValue; readonly Input: string }[];
}

type ResourceDefinition = ReturnType<Template['findResources']>[string];

interface ExampleStackDefinition {
    readonly id: string;
    readonly props?: StackProps;
}

const PYTHON_WORKSPACE_CONTEXT = 'crawlio:pythonWorkspace';
const UNUSUAL_WORKSPACE_NAME = 'work space "quoted" \'single\' $HOME;&';
const IAC_ROOT = join(__dirname, '..');
const REPOSITORY_ROOT = join(IAC_ROOT, '..', '..');
const OUTPUT_ROOT = join(IAC_ROOT, 'cdk.out', 'test', 'CrawlioExampleStack');
const APP_ENTRY_OUTPUT = join(OUTPUT_ROOT, 'appEntry');
const APP_ENTRY_SCRIPT = join('bin', 'iac.ts');
const APP_ENTRY_TIMEOUT_MS = 120_000;
const TS_NODE_BINARY = require.resolve('ts-node/dist/bin.js');
const APP_ENTRY_STACK_NAME = 'CrawlioExample';
const APP_ENTRY_DESCRIPTION = 'crawlio example deployment with synthetic names';

const LAKE_BUCKET_NAME = 'example-lake';
const CONFIG_BUCKET_NAME = 'example-config';
const CONFIG_KEY = 'crawlio/crawlio.config.json';
const CONFIG_URI = `s3://${CONFIG_BUCKET_NAME}/${CONFIG_KEY}`;
const DATABASE = 'example_lake';
const LAKE_TABLES = ['inventory', 'rates', 'customers'];
const EVENT_BUS_NAME = 'crawlio-events';
const LAKE_PREFIXES = ['lake/inventory/', 'lake/rates/', 'lake/customers/'];
const SOURCE_EVENTS = ['s3:ObjectCreated:*', 's3:ObjectRemoved:*', 's3:LifecycleExpiration:*'];
const ARCHIVE_OBJECTS_KEY_PATTERN = 'crawlio/*';
const ARCHIVE_PLAN_OBJECTS_KEY_PATTERN = 'crawlio/reconcile/*';
const CRAWLIO_HANDLER_PREFIX = '^crawlio\\.handlers\\.';
const ACCOUNT_ID_LIKE_NUMBER = /\b\d{12}\b/;
const REGION_LIKE_NAME = /\b(?:us|eu|ap|sa|ca|me|af|il|mx|cn)(?:-gov)?-[a-z]+-\d\b/;
const S3_SERVICE_PRINCIPAL = JSON.stringify({ Service: 's3.amazonaws.com' });
const STACK_DESCRIPTION = 'crawlio example with caller supplied props';
const STACK_TAGS: { readonly [key: string]: string } = { owner: 'data-platform', environment: 'example' };

const INVALID_PYTHON_WORKSPACES: { readonly description: string; readonly value: unknown }[] = [
    { description: 'an empty string', value: '' },
    { description: 'only spaces', value: '   ' },
    { description: 'only a tab and a newline', value: '\t\n' },
    { description: 'a number', value: 42 },
    { description: 'zero', value: 0 },
    { description: 'true', value: true },
    { description: 'false', value: false },
    { description: 'null', value: null },
    { description: 'a list of paths', value: [REPOSITORY_ROOT]}
];

const INGEST_HANDLER = 'crawlio.handlers.ingest.handler';
const LIST_TABLES_HANDLER = 'crawlio.handlers.reconcile.list_tables';
const PLAN_TABLE_HANDLER = 'crawlio.handlers.reconcile.plan_table';
const APPLY_PARTITION_HANDLER = 'crawlio.handlers.reconcile.apply_partition';
const SUMMARIZE_RUN_HANDLER = 'crawlio.handlers.reconcile.summarize_run';

const CRAWLIO_FUNCTIONS = [
    { name: 'ingest', handler: INGEST_HANDLER },
    { name: 'list tables', handler: LIST_TABLES_HANDLER },
    { name: 'plan table', handler: PLAN_TABLE_HANDLER },
    { name: 'apply partition', handler: APPLY_PARTITION_HANDLER }
];

const DATA_PROCESSING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ handler }) => handler === INGEST_HANDLER || handler === APPLY_PARTITION_HANDLER);
const NON_PUBLISHING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ handler }) => handler === LIST_TABLES_HANDLER || handler === PLAN_TABLE_HANDLER);
const CATALOG_READING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ handler }) => handler !== LIST_TABLES_HANDLER);

const RECONCILE_STATE_MACHINES = [
    { name: 'ReconcileAll', logicalId: (example: SynthesizedExample) => example.reconcileAllId },
    { name: 'ReconcileTable', logicalId: (example: SynthesizedExample) => example.reconcileTableId }
];

const STATE_MACHINE_FAILURE_METRICS = ['ExecutionsFailed', 'ExecutionsTimedOut', 'ExecutionsAborted'];
const STATE_MACHINE_ALARMS = RECONCILE_STATE_MACHINES.flatMap(({ name, logicalId }) =>
    STATE_MACHINE_FAILURE_METRICS.map((metricName) => ({ name, logicalId, metricName }))
);

const BASE_ALLOWED_ACTIONS = ['s3:GetObject', 's3:ListBucket'];
const DATA_PROCESSING_ALLOWED_ACTIONS = sortedUnique([
    ...BASE_ALLOWED_ACTIONS,
    ...GLUE_READ_ACTIONS,
    ...GLUE_WRITE_ACTIONS,
    ...STATE_READ_WRITE_ACTIONS,
    's3:GetObjectVersion',
    's3:PutObject',
    'events:PutEvents'
]);
const ALLOWED_ACTIONS_BY_HANDLER = [
    { name: 'ingest', handler: INGEST_HANDLER, actions: sortedUnique([...DATA_PROCESSING_ALLOWED_ACTIONS, ...INGEST_QUEUE_CONSUME_ACTIONS]) },
    { name: 'list tables', handler: LIST_TABLES_HANDLER, actions: ['s3:GetObject']},
    {
        name: 'plan table',
        handler: PLAN_TABLE_HANDLER,
        actions: sortedUnique([...BASE_ALLOWED_ACTIONS, ...GLUE_READ_ACTIONS, ...STATE_READ_ACTIONS, 's3:PutObject'])
    },
    { name: 'apply partition', handler: APPLY_PARTITION_HANDLER, actions: DATA_PROCESSING_ALLOWED_ACTIONS }
];

const STATE_TABLE_IDENTITY = {
    GlobalSecondaryIndexes: Match.arrayWith([Match.objectLike({ IndexName: 'gsi1' })]),
    TimeToLiveSpecification: Match.absent()
};

const OBJECTS_TABLE_IDENTITY = {
    TimeToLiveSpecification: { AttributeName: 'expiresAt', Enabled: true }
};

const RESOURCE_COUNTS = [
    { type: 'AWS::DynamoDB::Table', count: 2, description: 'DynamoDB tables' },
    { type: 'AWS::S3::Bucket', count: 1, description: 'S3 bucket (the archive)' },
    { type: 'AWS::SQS::Queue', count: 3, description: 'SQS queues' },
    { type: 'AWS::SNS::Topic', count: 1, description: 'SNS topic' },
    { type: 'AWS::StepFunctions::StateMachine', count: 2, description: 'state machines' },
    { type: 'AWS::Events::Rule', count: 1, description: 'schedule rule' },
    { type: 'AWS::CloudWatch::Alarm', count: 11, description: 'alarms' },
    { type: 'AWS::IAM::ManagedPolicy', count: 0, description: 'managed policies' },
    { type: 'AWS::Lambda::EventSourceMapping', count: 1, description: 'event source mapping' }
];

function resolvedArn(describe: (probe: Stack) => string): JsonValue {
    const probe = new Stack(new App(), 'ArnProbe');

    return probe.resolve(describe(probe));
}

function eventBusArn(name: string): JsonValue {
    return resolvedArn((probe) => EventBus.fromEventBusName(probe, 'Bus', name).eventBusArn);
}

function glueArn(resource: string, resourceName: string): JsonValue {
    return resolvedArn((probe) => probe.formatArn({ service: 'glue', resource, resourceName, arnFormat: ArnFormat.SLASH_RESOURCE_NAME }));
}

function bucketArn(bucketName: string): JsonValue {
    return resolvedArn((probe) => Bucket.fromBucketName(probe, 'Bucket', bucketName).bucketArn);
}

function objectArn(bucketName: string, keyPattern: string): JsonValue {
    return resolvedArn((probe) => Bucket.fromBucketName(probe, 'Bucket', bucketName).arnForObjects(keyPattern));
}

function synthesizeStacks(name: string, definitions: ExampleStackDefinition[], pythonWorkspace: string): CloudAssembly {
    const app = new App({ context: { ...BUNDLING_SKIPPED_CONTEXT, [PYTHON_WORKSPACE_CONTEXT]: pythonWorkspace }, outdir: join(OUTPUT_ROOT, name) });
    for (const { id, props } of definitions) {
        new CrawlioExampleStack(app, id, props);
    }

    return app.synth();
}

class SynthesizedExample {
    static synthesize(name: string, pythonWorkspace?: unknown): SynthesizedExample {
        const outputDirectory = join(OUTPUT_ROOT, name);
        const context = pythonWorkspace === undefined ? BUNDLING_SKIPPED_CONTEXT : { ...BUNDLING_SKIPPED_CONTEXT, [PYTHON_WORKSPACE_CONTEXT]: pythonWorkspace };
        const app = new App({ context, outdir: outputDirectory });

        return new SynthesizedExample(Template.fromStack(new CrawlioExampleStack(app, 'ExampleStack')), outputDirectory);
    }

    static fromTemplate(template: { [key: string]: JsonValue }, outputDirectory: string): SynthesizedExample {
        return new SynthesizedExample(Template.fromJSON(template), outputDirectory);
    }

    private constructor(readonly template: Template, private readonly outputDirectory: string) {}

    get serialized(): string {
        return JSON.stringify(this.template.toJSON());
    }

    get stateTableId(): string {
        return this.onlyLogicalId('AWS::DynamoDB::Table', STATE_TABLE_IDENTITY);
    }

    get objectsTableId(): string {
        return this.onlyLogicalId('AWS::DynamoDB::Table', OBJECTS_TABLE_IDENTITY);
    }

    get archiveBucketId(): string {
        return this.onlyLogicalId('AWS::S3::Bucket', {});
    }

    get alarmTopicId(): string {
        return this.onlyLogicalId('AWS::SNS::Topic', {});
    }

    get ingestQueueId(): string {
        return this.onlyLogicalId('AWS::SQS::Queue', { RedrivePolicy: Match.anyValue() });
    }

    get ingestQueueArn(): JsonValue {
        return { 'Fn::GetAtt': [this.ingestQueueId, 'Arn']};
    }

    get ingestFunctionId(): string {
        return this.onlyLogicalId('AWS::Lambda::Function', { Handler: INGEST_HANDLER });
    }

    get reconcileAllId(): string {
        const definitions = this.stateMachineDefinitions;
        const [startingAnotherMachine] = definitions.filter(([logicalId, definition]) =>
            definitions.some(([otherId]) => otherId !== logicalId && definition.includes(`{"Ref":"${otherId}"}`))
        );

        return startingAnotherMachine[0];
    }

    get reconcileTableId(): string {
        const [reconcileTable] = this.stateMachineDefinitions.map(([logicalId]) => logicalId).filter((logicalId) => logicalId !== this.reconcileAllId);

        return reconcileTable;
    }

    get crawlioFunctions(): LambdaFunctionProperties[] {
        const functions = this.template.findResources('AWS::Lambda::Function', {
            Properties: { Handler: Match.stringLikeRegexp(CRAWLIO_HANDLER_PREFIX) }
        });

        return Object.values(functions).map((definition): LambdaFunctionProperties => definition.Properties);
    }

    get assetKeys(): string[] {
        return [...new Set(this.crawlioFunctions.map((lambdaFunction) => lambdaFunction.Code.S3Key))];
    }

    get assetSourcePath(): string {
        const [assetKey] = this.assetKeys;

        return sourcePathOfFileAsset(this.outputDirectory, assetKey);
    }

    get lakeQueueNotifications(): JsonValue[] {
        const [, notifications] = this.onlyResource('Custom::S3BucketNotifications', { BucketName: LAKE_BUCKET_NAME });

        return notifications.Properties.NotificationConfiguration.QueueConfigurations;
    }

    get s3QueueStatements(): PolicyStatement[] {
        const queuePolicies = Object.values(this.template.findResources('AWS::SQS::QueuePolicy'));

        return queuePolicies
            .flatMap((policy): PolicyStatement[] => policy.Properties.PolicyDocument.Statement)
            .filter((statement) => JSON.stringify(statement.Principal) === S3_SERVICE_PRINCIPAL);
    }

    get scheduleRule(): ScheduleRuleProperties {
        const [, rule] = this.onlyResource('AWS::Events::Rule', {});

        return rule.Properties;
    }

    get alarmMetricNames(): string[] {
        const alarms = Object.values(this.template.findResources('AWS::CloudWatch::Alarm'));

        return alarms.map((alarm): string => alarm.Properties.MetricName).sort();
    }

    get namedBuckets(): string[] {
        const arnBuckets = this.serialized.matchAll(/:s3:::([a-z0-9.-]+)/g);
        const uriBuckets = this.serialized.matchAll(/s3:\/\/([a-z0-9.-]+)/g);
        const propertyBuckets = this.serialized.matchAll(/"BucketName":"([^"]+)"/g);
        const names = [...arnBuckets, ...uriBuckets, ...propertyBuckets].map(([, name]) => name);

        return [...new Set(names)].sort();
    }

    permissionsOf(handler: string): RolePermissions {
        return new CrawlioResources(this.template).permissionsOfFunction(handler);
    }

    environmentVariableNamesOf(handler: string): string[] {
        const resources = new CrawlioResources(this.template);

        return Object.keys(resources.environmentOf(resources.functionHandledBy(handler))).sort();
    }

    allowedResourcesFor(handler: string, action: string): string[] {
        return this.permissionsOf(handler).allowed.granting(action).resources;
    }

    private get stateMachineDefinitions(): [string, string][] {
        const stateMachines = this.template.findResources('AWS::StepFunctions::StateMachine');

        return Object.entries(stateMachines).map(([logicalId, stateMachine]): [string, string] => [
            logicalId,
            JSON.stringify(stateMachine.Properties.DefinitionString)
        ]);
    }

    private onlyLogicalId(type: string, properties: object): string {
        const [logicalId] = this.onlyResource(type, properties);

        return logicalId;
    }

    private onlyResource(type: string, properties: object): [string, ResourceDefinition] {
        const pattern = Object.keys(properties).length === 0 ? {} : { Properties: properties };
        const matches = Object.entries(this.template.findResources(type, pattern));
        if (matches.length !== 1) {
            throw new Error(`Expected one ${type} matching ${JSON.stringify(properties)} but found ${matches.length}`);
        }

        return matches[0];
    }
}

describe('CrawlioExampleStack', () => {
    let workspace: UvWorkspaceFixture;
    let example: SynthesizedExample;

    beforeAll(() => {
        workspace = UvWorkspaceFixture.create('exampleStack');
        example = SynthesizedExample.synthesize('fixtureCode', workspace.root);
    });

    afterAll(() => {
        workspace.remove();
    });

    describe('resources', () => {
        it.each(RESOURCE_COUNTS)('creates $count $description', ({ type, count }) => {
            example.template.resourceCountIs(type, count);
        });

        it('creates exactly the five crawlio handlers next to the notification handler CDK adds', () => {
            const handlers = example.crawlioFunctions.map((lambdaFunction) => lambdaFunction.Handler);

            expect(handlers.sort()).toEqual(
                [APPLY_PARTITION_HANDLER, INGEST_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, SUMMARIZE_RUN_HANDLER].sort()
            );
        });

        it('lets CDK name the archive bucket', () => {
            example.template.hasResourceProperties('AWS::S3::Bucket', { BucketName: Match.absent() });
        });
    });

    describe('functions', () => {
        it.each(CRAWLIO_FUNCTIONS)('runs the $name function on Python 3.14 for arm64 with 1024 MB', ({ handler }) => {
            example.template.hasResourceProperties('AWS::Lambda::Function', {
                Handler: handler,
                Runtime: 'python3.14',
                Architectures: ['arm64'],
                MemorySize: 1024
            });
        });

        it('gives all five functions the same zipped code asset', () => {
            const { assetKeys } = example;

            expect(assetKeys).toHaveLength(1);
            expect(assetKeys[0]).toMatch(/\.zip$/);
        });
    });

    describe('function environment', () => {
        it.each(CRAWLIO_FUNCTIONS)('tells the $name function where its config document lives', ({ handler }) => {
            example.template.hasResourceProperties('AWS::Lambda::Function', {
                Handler: handler,
                Environment: { Variables: { CRAWLIO_CONFIG_URI: CONFIG_URI }}
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function the state and objects tables', ({ handler }) => {
            example.template.hasResourceProperties('AWS::Lambda::Function', {
                Handler: handler,
                Environment: {
                    Variables: {
                        CRAWLIO_STATE_TABLE: { Ref: example.stateTableId },
                        CRAWLIO_OBJECTS_TABLE: { Ref: example.objectsTableId }
                    }
                }
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('archives for the $name function under the crawlio prefix of the archive bucket', ({ handler }) => {
            example.template.hasResourceProperties('AWS::Lambda::Function', {
                Handler: handler,
                Environment: {
                    Variables: {
                        CRAWLIO_ARCHIVE_URI: { 'Fn::Join': ['', ['s3://', { Ref: example.archiveBucketId }, '/crawlio/']]}
                    }
                }
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('lets the $name function change the catalog', ({ handler }) => {
            example.template.hasResourceProperties('AWS::Lambda::Function', {
                Handler: handler,
                Environment: { Variables: { CRAWLIO_DRY_RUN: 'false' }}
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('logs the $name function at INFO', ({ handler }) => {
            example.template.hasResourceProperties('AWS::Lambda::Function', {
                Handler: handler,
                Environment: { Variables: { CRAWLIO_LOG_LEVEL: 'INFO' }}
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function exactly the six runtime variables and no event bus name', ({ handler }) => {
            expect(example.environmentVariableNamesOf(handler)).toEqual(RUNTIME_ENVIRONMENT_VARIABLES);
        });
    });

    describe('ingest event source', () => {
        it('reads the ingest queue with the ingest function', () => {
            example.template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                EventSourceArn: example.ingestQueueArn,
                FunctionName: { Ref: example.ingestFunctionId }
            });
        });

        it('reports failed messages individually', () => {
            example.template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                FunctionResponseTypes: ['ReportBatchItemFailures']
            });
        });

        it('runs at most ten ingest invocations at once', () => {
            example.template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                ScalingConfig: { MaximumConcurrency: 10 }
            });
        });

        it('hands the ingest function ten messages per batch', () => {
            example.template.hasResourceProperties('AWS::Lambda::EventSourceMapping', { BatchSize: 10 });
        });
    });

    describe('runtime permissions', () => {
        it.each(ALLOWED_ACTIONS_BY_HANDLER)('allows the $name function exactly the actions it needs', ({ handler, actions }) => {
            expect(example.permissionsOf(handler).allowed.actions).toEqual(actions);
        });

        it.each(CRAWLIO_FUNCTIONS)('denies the $name function deleting tables and databases from the catalog on every resource', ({ handler }) => {
            const denials = example.permissionsOf(handler).denied.all;

            const denied = denials.map((statement) => ({ actions: [...statement.actions].sort(), resources: statement.resources }));

            expect(denied).toEqual([{ actions: sortedUnique(GLUE_DENIED_ACTIONS), resources: ['*']}]);
        });

        it.each(NEVER_GRANTED_ACTIONS)('never mentions the operator-only %s action', (action) => {
            expect(example.serialized).not.toContain(action.replace(/^[a-z]+:/, ''));
        });

        it.each(CRAWLIO_FUNCTIONS)('allows the $name function no wildcard action', ({ handler }) => {
            const wildcardActions = example.permissionsOf(handler).allowed.actions.filter((action) => action.includes('*'));

            expect(wildcardActions).toEqual([]);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('allows the $name function to publish events to the crawlio-events bus only', ({ handler }) => {
            expect(example.allowedResourcesFor(handler, 'events:PutEvents')).toEqual([canonicalForm(eventBusArn(EVENT_BUS_NAME))]);
        });

        it.each(NON_PUBLISHING_FUNCTIONS)('keeps the $name function from publishing events', ({ handler }) => {
            expect(example.permissionsOf(handler).statements.servicing('events').size).toBe(0);
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function no key access because the example has no data encryption keys', ({ handler }) => {
            expect(example.permissionsOf(handler).statements.servicing('kms').size).toBe(0);
        });

        it.each(CATALOG_READING_FUNCTIONS)('scopes catalog reads of the $name function to the example_lake database and exactly its three tables', ({ handler }) => {
            const resources = example.allowedResourcesFor(handler, 'glue:GetTable');

            const tableArns = LAKE_TABLES.map((table) => canonicalForm(glueArn('table', `${DATABASE}/${table}`)));

            expect(resources).toEqual(expect.arrayContaining([canonicalForm(glueArn('database', DATABASE)), ...tableArns]));
            expect(resources).toHaveLength(2 + tableArns.length);
            expect(resources).not.toContain(canonicalForm(glueArn('table', `${DATABASE}/*`)));
            expect(resources).not.toContain('*');
        });

        it('allows no Glue action on a wildcard resource anywhere in the template', () => {
            expect(GlueAllowances.inTemplate(new CrawlioResources(example.template)).wildcardResources).toEqual([]);
        });

        it('allows no Glue action on a table of example_lake that is not listed', () => {
            const allowances = GlueAllowances.inTemplate(new CrawlioResources(example.template));

            expect(allowances.isAllowedOn(glueTableArn(DATABASE, 'unlisted'))).toBe(false);
            expect(LAKE_TABLES.map((table) => allowances.isAllowedOn(glueTableArn(DATABASE, table)))).toEqual([true, true, true]);
        });

        it('gives the list tables function no catalog access', () => {
            expect(example.permissionsOf(LIST_TABLES_HANDLER).statements.servicing('glue').allowed.size).toBe(0);
        });

        it('lets only the ingest and apply partition functions change the catalog', () => {
            const functionsChangingTheCatalog = CRAWLIO_FUNCTIONS.filter(({ handler }) => example.allowedResourcesFor(handler, 'glue:CreateTable').length > 0);

            expect(functionsChangingTheCatalog).toEqual(DATA_PROCESSING_FUNCTIONS);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)(
            'reads lake objects of the $name function only under the prefixes it receives notifications for',
            ({ handler }) => {
                const lakeObjects = example.allowedResourcesFor(handler, 's3:GetObject').filter((resource) => resource.includes(`:s3:::${LAKE_BUCKET_NAME}`));

                const expectedObjects = LAKE_PREFIXES.map((prefix) => canonicalForm(objectArn(LAKE_BUCKET_NAME, `${prefix}*`)));

                expect(lakeObjects).toHaveLength(LAKE_PREFIXES.length);
                expect(lakeObjects).toEqual(expect.arrayContaining(expectedObjects));
            }
        );

        it.each(NON_PUBLISHING_FUNCTIONS)('keeps the $name function from reading lake objects', ({ handler }) => {
            const lakeObjects = example.allowedResourcesFor(handler, 's3:GetObject').filter((resource) => resource.includes(`:s3:::${LAKE_BUCKET_NAME}`));

            expect(lakeObjects).toEqual([]);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('reads lake object versions of the $name function under exactly the prefixes it reads lake objects from', ({ handler }) => {
            const expectedObjects = LAKE_PREFIXES.map((prefix) => canonicalForm(objectArn(LAKE_BUCKET_NAME, `${prefix}*`)));

            expect(example.allowedResourcesFor(handler, 's3:GetObjectVersion')).toEqual(sortedUnique(expectedObjects));
        });

        it.each(NON_PUBLISHING_FUNCTIONS)('keeps the $name function from reading object versions', ({ handler }) => {
            expect(example.allowedResourcesFor(handler, 's3:GetObjectVersion')).toEqual([]);
        });

        it.each(CATALOG_READING_FUNCTIONS)('lists the lake bucket for the $name function', ({ handler }) => {
            expect(example.allowedResourcesFor(handler, 's3:ListBucket')).toEqual([canonicalForm(bucketArn(LAKE_BUCKET_NAME))]);
        });

        it.each(CATALOG_READING_FUNCTIONS)('lists the lake bucket for the $name function under exactly the lake prefixes and their wildcard forms', ({ handler }) => {
            const prefixConditions = example.permissionsOf(handler).allowed.granting('s3:ListBucket').conditionValuesByResource('StringLike', 's3:prefix');

            expect(prefixConditions).toEqual({
                [canonicalForm(bucketArn(LAKE_BUCKET_NAME))]: sortedUnique([...LAKE_PREFIXES, ...LAKE_PREFIXES.map((prefix) => `${prefix}*`)])
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('lets the $name function read the config document', ({ handler }) => {
            expect(example.allowedResourcesFor(handler, 's3:GetObject')).toContainEqual(canonicalForm(objectArn(CONFIG_BUCKET_NAME, CONFIG_KEY)));
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function write only under the archive prefix', ({ handler }) => {
            const archiveObjects = `{{GetAtt:${example.archiveBucketId}.Arn}}/${ARCHIVE_OBJECTS_KEY_PATTERN}`;

            expect(example.allowedResourcesFor(handler, 's3:PutObject')).toEqual([archiveObjects]);
        });

        it('lets the plan table function write only plan files under the archive reconcile prefix', () => {
            const planObjects = `{{GetAtt:${example.archiveBucketId}.Arn}}/${ARCHIVE_PLAN_OBJECTS_KEY_PATTERN}`;

            expect(example.allowedResourcesFor(PLAN_TABLE_HANDLER, 's3:PutObject')).toEqual([planObjects]);
        });

        it('lets the plan table function get items of the state table only, without its indexes or the objects table', () => {
            const stateTable = `{{GetAtt:${example.stateTableId}.Arn}}`;

            expect(example.allowedResourcesFor(PLAN_TABLE_HANDLER, 'dynamodb:GetItem')).toEqual([stateTable]);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function change the state table and the objects table', ({ handler }) => {
            const stateTable = `{{GetAtt:${example.stateTableId}.Arn}}`;
            const objectsTable = `{{GetAtt:${example.objectsTableId}.Arn}}`;

            expect(example.allowedResourcesFor(handler, 'dynamodb:PutItem')).toEqual([objectsTable, stateTable, `${stateTable}/index/*`].sort());
        });

        it('lets the ingest function consume the ingest queue', () => {
            const consumed = example.permissionsOf(INGEST_HANDLER).allowed.servicing('sqs');

            expect(consumed.actions).toEqual(sortedUnique(INGEST_QUEUE_CONSUME_ACTIONS));
            expect(consumed.resources).toEqual([`{{GetAtt:${example.ingestQueueId}.Arn}}`]);
        });
    });

    describe('DynamoDB tables', () => {
        it('keeps point-in-time recovery and a gsi1 status index on the state table', () => {
            example.template.hasResourceProperties('AWS::DynamoDB::Table', {
                BillingMode: 'PAY_PER_REQUEST',
                PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
                GlobalSecondaryIndexes: [
                    {
                        IndexName: 'gsi1',
                        KeySchema: [
                            { AttributeName: 'gsi1pk', KeyType: 'HASH' },
                            { AttributeName: 'gsi1sk', KeyType: 'RANGE' }
                        ]
                    }
                ]
            });
        });

        it('expires object receipts through the expiresAt attribute', () => {
            example.template.hasResourceProperties('AWS::DynamoDB::Table', {
                BillingMode: 'PAY_PER_REQUEST',
                TimeToLiveSpecification: { AttributeName: 'expiresAt', Enabled: true }
            });
        });
    });

    describe('alarms', () => {
        it('notifies the alarm topic from every alarm', () => {
            example.template.allResourcesProperties('AWS::CloudWatch::Alarm', {
                AlarmActions: [{ Ref: example.alarmTopicId }]
            });
        });

        it('watches both dead-letter queues, ingest errors, ingest queue age, publishing receipts and both state machines', () => {
            expect(example.alarmMetricNames).toEqual([
                'ApproximateAgeOfOldestMessage',
                'ApproximateNumberOfMessagesVisible',
                'ApproximateNumberOfMessagesVisible',
                'Errors',
                'ExecutionsAborted',
                'ExecutionsAborted',
                'ExecutionsFailed',
                'ExecutionsFailed',
                'ExecutionsTimedOut',
                'ExecutionsTimedOut',
                'OldestPublishingReceiptAgeSeconds'
            ]);
        });

        it('alarms when the oldest ingest message is older than 15 minutes', () => {
            example.template.hasResourceProperties('AWS::CloudWatch::Alarm', {
                MetricName: 'ApproximateAgeOfOldestMessage',
                Threshold: 900
            });
        });

        it.each(STATE_MACHINE_ALARMS)('alarms when an execution of the $name state machine reports $metricName', ({ logicalId, metricName }) => {
            example.template.hasResourceProperties('AWS::CloudWatch::Alarm', {
                Namespace: 'AWS/States',
                MetricName: metricName,
                Dimensions: [{ Name: 'StateMachineArn', Value: { Ref: logicalId(example) }}],
                Statistic: 'Sum',
                Period: 300,
                EvaluationPeriods: 1,
                Threshold: 0,
                ComparisonOperator: 'GreaterThanThreshold',
                TreatMissingData: 'notBreaching'
            });
        });
    });

    describe('S3 notifications', () => {
        it('sends nine notifications for the example lake', () => {
            expect(example.lakeQueueNotifications).toHaveLength(9);
        });

        it.each(LAKE_PREFIXES)('queues every source event under %s for ingest', (prefix) => {
            const expectedNotifications = SOURCE_EVENTS.map((event) =>
                expect.objectContaining({
                    Events: [event],
                    Filter: { Key: { FilterRules: [{ Name: 'prefix', Value: prefix }]}},
                    QueueArn: example.ingestQueueArn
                })
            );

            expect(example.lakeQueueNotifications).toEqual(expect.arrayContaining(expectedNotifications));
        });
    });

    describe('ingest queue policy', () => {
        it('lets the S3 service send messages to the ingest queue', () => {
            example.template.hasResourceProperties('AWS::SQS::QueuePolicy', {
                Queues: [{ Ref: example.ingestQueueId }],
                PolicyDocument: {
                    Statement: Match.arrayWith([
                        Match.objectLike({
                            Effect: 'Allow',
                            Principal: { Service: 's3.amazonaws.com' },
                            Action: Match.arrayWith(['sqs:SendMessage']),
                            Resource: example.ingestQueueArn
                        })
                    ])
                }
            });
        });

        it('limits what the S3 service may send to the example lake bucket and the account of the stack', () => {
            const conditions = example.s3QueueStatements.map((statement) => statement.Condition);

            expect(conditions).toEqual([
                {
                    ArnEquals: { 'aws:SourceArn': bucketArn(LAKE_BUCKET_NAME) },
                    StringEquals: { 'aws:SourceAccount': { Ref: 'AWS::AccountId' }}
                }
            ]);
        });

        it('gives the S3 service only the queue actions bucket notifications need', () => {
            const actions = example.s3QueueStatements.flatMap((statement) => statement.Action);

            expect(sortedUnique(actions)).toEqual(['sqs:GetQueueAttributes', 'sqs:GetQueueUrl', 'sqs:SendMessage']);
        });
    });

    describe('reconcile schedule', () => {
        it('starts the ReconcileAll state machine once a day to apply recent changes', () => {
            const { ScheduleExpression, Targets } = example.scheduleRule;

            expect(ScheduleExpression).toBe('rate(1 day)');
            expect(Targets).toHaveLength(1);
            expect(Targets[0].Arn).toEqual({ Ref: example.reconcileAllId });
            expect(JSON.parse(Targets[0].Input)).toEqual({ apply: true, scope: 'recent' });
        });
    });

    describe('synthetic names', () => {
        it('contains nothing that looks like an AWS account id', () => {
            expect(example.serialized).not.toMatch(ACCOUNT_ID_LIKE_NUMBER);
        });

        it('names only the example lake and config buckets', () => {
            expect(example.namedBuckets).toEqual([CONFIG_BUCKET_NAME, LAKE_BUCKET_NAME]);
        });
    });

    describe('deployment environment', () => {
        it('resolves the account and region through pseudo-parameters at deploy time', () => {
            expect(example.serialized).toContain('{"Ref":"AWS::AccountId"}');
            expect(example.serialized).toContain('{"Ref":"AWS::Region"}');
        });

        it('contains no hard-coded region', () => {
            expect(example.serialized).not.toMatch(REGION_LIKE_NAME);
        });
    });

    describe('given stack props', () => {
        let stackArtifact: CloudFormationStackArtifact;

        beforeAll(() => {
            const props = { description: STACK_DESCRIPTION, tags: STACK_TAGS };

            [stackArtifact] = synthesizeStacks('stackProps', [{ id: 'ExampleStack', props }], workspace.root).stacks;
        });

        it('describes the stack with the given description', () => {
            expect(stackArtifact.template.Description).toBe(STACK_DESCRIPTION);
        });

        it('tags the stack with the given tags', () => {
            expect(stackArtifact.tags).toEqual(STACK_TAGS);
        });
    });

    describe('given two example stacks in one app', () => {
        let assembly: CloudAssembly;

        beforeAll(() => {
            assembly = synthesizeStacks('twoStacks', [{ id: 'FirstExample' }, { id: 'SecondExample' }], workspace.root);
        });

        it('creates the full set of resources in each stack', () => {
            const templates = assembly.stacks.map((stack) => Template.fromJSON(stack.template));

            expect(templates).toHaveLength(2);
            for (const template of templates) {
                for (const { type, count } of RESOURCE_COUNTS) {
                    template.resourceCountIs(type, count);
                }
            }
        });

        it('imports and exports no value from each other', () => {
            const sharingStacks = assembly.stacks.filter((stack) => JSON.stringify(stack.template).includes('Fn::ImportValue') || stack.template.Outputs !== undefined);

            expect(sharingStacks.map((stack) => stack.stackName)).toEqual([]);
        });

        it('deploys independently of each other', () => {
            const stackDependencies = assembly.stacks.flatMap((stack) => stack.dependencies.filter((dependency) => dependency instanceof CloudFormationStackArtifact));

            expect(stackDependencies).toEqual([]);
        });
    });

    describe('Python workspace', () => {
        describe('given a Python workspace in the context', () => {
            it('uses exactly the directory the context points to as the Lambda asset', () => {
                expect(example.assetSourcePath).toBe(workspace.root);
            });
        });

        describe('given a relative Python workspace in the context', () => {
            let workingDirectory: jest.SpiedFunction<typeof process.cwd>;

            beforeEach(() => {
                workingDirectory = jest.spyOn(process, 'cwd').mockReturnValue(dirname(workspace.root));
            });

            afterEach(() => {
                workingDirectory.mockRestore();
            });

            it('resolves it against the working directory', () => {
                const relativeExample = SynthesizedExample.synthesize('relativeWorkspace', basename(workspace.root));

                expect(relativeExample.assetSourcePath).toBe(workspace.root);
            });
        });

        describe('given a relative Python workspace that climbs out of the working directory', () => {
            let workingDirectory: jest.SpiedFunction<typeof process.cwd>;

            beforeEach(() => {
                workingDirectory = jest.spyOn(process, 'cwd').mockReturnValue(join(workspace.root, dirname(INFRASTRUCTURE_FILE)));
            });

            afterEach(() => {
                workingDirectory.mockRestore();
            });

            it('resolves it against the working directory', () => {
                const climbingExample = SynthesizedExample.synthesize('climbingWorkspace', join('..', '..', '..'));

                expect(climbingExample.assetSourcePath).toBe(workspace.root);
            });
        });

        describe('given a Python workspace with a trailing path separator', () => {
            it('uses the directory itself as the Lambda asset', () => {
                const separatedExample = SynthesizedExample.synthesize('separatedWorkspace', `${workspace.root}${sep}`);

                expect(separatedExample.assetSourcePath).toBe(workspace.root);
            });
        });

        describe('given a Python workspace whose name is full of shell metacharacters', () => {
            let unusualWorkspace: UvWorkspaceFixture;

            beforeEach(() => {
                unusualWorkspace = UvWorkspaceFixture.create(UNUSUAL_WORKSPACE_NAME);
            });

            afterEach(() => {
                unusualWorkspace.remove();
            });

            it('uses exactly that directory as the Lambda asset', () => {
                const unusualExample = SynthesizedExample.synthesize('unusualWorkspace', unusualWorkspace.root);

                expect(unusualExample.assetSourcePath).toBe(unusualWorkspace.root);
            });
        });

        describe('given an existing directory that is not a uv workspace', () => {
            let plainDirectory: ScratchDirectory;

            beforeEach(() => {
                plainDirectory = ScratchDirectory.create('exampleStackPlainDirectory');
            });

            afterEach(() => {
                plainDirectory.remove();
            });

            it('refuses to construct the stack and names the directory and the files it lacks', () => {
                const message = messageThrownBy(() => SynthesizedExample.synthesize('plainWorkspace', plainDirectory.path));

                expect(message).toContain(plainDirectory.path);
                expect([ROOT_PROJECT_FILE, UV_LOCK_FILE, CRAWLIO_PROJECT_FILE, CRAWLIO_SOURCE_DIRECTORY].filter((path) => !message.includes(path))).toEqual([]);
            });

            describe('which is also what the default workspace resolves to', () => {
                let workingDirectory: jest.SpiedFunction<typeof process.cwd>;

                beforeEach(() => {
                    workingDirectory = jest.spyOn(process, 'cwd').mockReturnValue(plainDirectory.makeDirectory(join('one', 'two')));
                });

                afterEach(() => {
                    workingDirectory.mockRestore();
                });

                it('refuses to construct the stack and names the resolved default', () => {
                    expect(() => SynthesizedExample.synthesize('plainDefaultWorkspace')).toThrow(plainDirectory.path);
                });
            });
        });

        describe('given a file as the Python workspace', () => {
            it('refuses to construct the stack and names the file', () => {
                const lockFile = join(workspace.root, UV_LOCK_FILE);

                expect(() => SynthesizedExample.synthesize('fileWorkspace', lockFile)).toThrow(lockFile);
            });
        });

        describe.each(INVALID_PYTHON_WORKSPACES)('given $description as the Python workspace in the context', ({ value }) => {
            it('refuses to construct the stack and names the context key', () => {
                expect(() => SynthesizedExample.synthesize('invalidWorkspace', value)).toThrow(PYTHON_WORKSPACE_CONTEXT);
            });
        });

        describe('given no Python workspace in the context', () => {
            let workingDirectory: jest.SpiedFunction<typeof process.cwd>;
            let defaultExample: SynthesizedExample;

            beforeAll(() => {
                workingDirectory = jest.spyOn(process, 'cwd').mockReturnValue(IAC_ROOT);
                defaultExample = SynthesizedExample.synthesize('defaultWorkspace');
            });

            afterAll(() => {
                workingDirectory.mockRestore();
            });

            it('gives all five functions a zipped code asset', () => {
                const { assetKeys } = defaultExample;

                expect(defaultExample.crawlioFunctions).toHaveLength(5);
                expect(assetKeys).toHaveLength(1);
                expect(assetKeys[0]).toMatch(/\.zip$/);
            });

            it('uses the repository root two levels above the working directory as the Lambda asset', () => {
                expect(defaultExample.assetSourcePath).toBe(REPOSITORY_ROOT);
            });
        });

        describe('given a Python workspace that does not exist', () => {
            it('refuses to construct the stack and names the workspace', () => {
                const missingWorkspace = join(workspace.root, 'noSuchWorkspace');

                expect(() => SynthesizedExample.synthesize('missingWorkspace', missingWorkspace)).toThrow(missingWorkspace);
            });
        });

        describe('given a Python workspace without a lock file', () => {
            let unlockedWorkspace: UvWorkspaceFixture;

            beforeEach(() => {
                unlockedWorkspace = UvWorkspaceFixture.create('exampleStackWithoutLock');
                unlockedWorkspace.delete(UV_LOCK_FILE);
            });

            afterEach(() => {
                unlockedWorkspace.remove();
            });

            it('refuses to construct the stack and names the workspace', () => {
                expect(() => SynthesizedExample.synthesize('unlockedWorkspace', unlockedWorkspace.root)).toThrow(unlockedWorkspace.root);
            });
        });
    });

    describe('app entry', () => {
        let assembly: CloudAssembly;
        let entryExample: SynthesizedExample;

        beforeAll(() => {
            rmSync(APP_ENTRY_OUTPUT, { recursive: true, force: true });
            execFileSync(process.execPath, [TS_NODE_BINARY, '--prefer-ts-exts', APP_ENTRY_SCRIPT], {
                cwd: IAC_ROOT,
                env: { ...process.env, CDK_OUTDIR: APP_ENTRY_OUTPUT, CDK_CONTEXT_JSON: JSON.stringify(BUNDLING_SKIPPED_CONTEXT) },
                stdio: 'pipe'
            });
            assembly = new CloudAssembly(APP_ENTRY_OUTPUT);
            entryExample = SynthesizedExample.fromTemplate(assembly.getStackByName(APP_ENTRY_STACK_NAME).template, APP_ENTRY_OUTPUT);
        }, APP_ENTRY_TIMEOUT_MS);

        it('synthesizes a single stack', () => {
            expect(assembly.stacks.map((stack) => stack.stackName)).toEqual([APP_ENTRY_STACK_NAME]);
        });

        it('describes the stack as the example with synthetic names', () => {
            expect(assembly.getStackByName(APP_ENTRY_STACK_NAME).template.Description).toBe(APP_ENTRY_DESCRIPTION);
        });

        it('builds the crawlio functions from the default uv workspace at the repository root', () => {
            expect(entryExample.crawlioFunctions).toHaveLength(5);
            expect(entryExample.assetSourcePath).toBe(REPOSITORY_ROOT);
        });

        it('leaves the account and region to the deploying CLI', () => {
            const { environment } = assembly.getStackByName(APP_ENTRY_STACK_NAME);

            expect(environment).toMatchObject({ account: UNKNOWN_ACCOUNT, region: UNKNOWN_REGION });
        });
    });
});
