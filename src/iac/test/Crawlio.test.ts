import { Duration, Stack } from 'aws-cdk-lib';
import { Match } from 'aws-cdk-lib/assertions';
import { EventBus, IEventBus, Schedule } from 'aws-cdk-lib/aws-events';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { Topic } from 'aws-cdk-lib/aws-sns';
import {
    APPLY_PARTITION_HANDLER,
    CRAWLIO_FUNCTIONS,
    INGEST_HANDLER,
    LIST_TABLES_HANDLER,
    PLAN_TABLE_HANDLER,
    SUMMARIZE_RUN_HANDLER
} from './support/CrawlioFunctions';
import {
    ARCHIVE_BUCKET_NAME,
    CONFIG_BUCKET_NAME,
    CONFIG_KEY,
    CrawlioFixture,
    LAKE_PREFIXES,
    createFixture
} from './support/CrawlioFixture';
import { CrawlioResources } from './support/CrawlioResources';
import {
    ACCOUNT_ID_REFERENCE,
    ARCHIVE_PREFIX,
    BASIC_EXECUTION_POLICY_ARN,
    DATA_PROCESSING_S3_ACTIONS,
    GLUE_DENIED_ACTIONS,
    GLUE_READ_ACTIONS,
    GLUE_WRITE_ACTIONS,
    INGEST_QUEUE_CONSUME_ACTIONS,
    NEVER_GRANTED_ACTIONS,
    OVERFLOW_POLICY_MARKER,
    PLAN_TABLE_S3_ACTIONS,
    RECONCILE_PREFIX,
    RUNTIME_ENVIRONMENT_VARIABLES,
    SOURCE_EVENTS,
    STATE_READ_ACTIONS,
    STATE_READ_WRITE_ACTIONS
} from './support/CrawlioContract';
import { PolicyStatements } from './support/PolicyStatements';
import { s3SendersOf, trustedSourceConditions } from './support/S3Senders';
import { invokedFunctionIdOf, isLambdaInvocation, itemProcessorStartOf, startedStateMachineIdOf } from './support/StateMachineDefinition';
import { TemplateResource } from './support/TemplateResource';
import { JsonObject, asNumber, canonicalForm, sortedUnique } from './support/TemplateJson';

const EVENT_BUS_NAMES = ['crawlio-events', 'crawlio-audit-events', 'default'];
const IMPORTED_KEY_ARNS = [
    'arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab',
    'arn:aws:kms:us-east-1:123456789012:key/9876fedc-ba98-7654-3210-fedcba987654'
];
const S3_GET_OBJECT_RESOURCE = /:states:::s3:getObject$/;
const START_EXECUTION_RESOURCE = ':states:::states:startExecution.sync';
const ALARM_BEHAVIOUR = { ComparisonOperator: 'GreaterThanThreshold', TreatMissingData: 'notBreaching' };
const STATE_MACHINE_FAILURE_METRICS = ['ExecutionsFailed', 'ExecutionsTimedOut', 'ExecutionsAborted'];
const DATA_PROCESSING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'ingest' || name === 'apply_partition');
const DATA_FREE_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'list_tables' || name === 'plan_table');
const BUCKET_LISTING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name !== 'list_tables');
const GLUE_ACCESS = [
    { name: 'ingest', handler: INGEST_HANDLER, actions: [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS]},
    { name: 'apply_partition', handler: APPLY_PARTITION_HANDLER, actions: [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS]},
    { name: 'plan_table', handler: PLAN_TABLE_HANDLER, actions: GLUE_READ_ACTIONS }
];
const FIXTURE_CONFIGURATIONS = [
    { name: 'a bare configuration', create: () => createFixture() },
    { name: 'event buses and data encryption keys', create: () => createWiredFixture() }
];

function importEventBuses(stack: Stack): IEventBus[] {
    return EVENT_BUS_NAMES.map((name) => EventBus.fromEventBusName(stack, `Bus-${name}`, name));
}

function importDataEncryptionKeys(stack: Stack): IKey[] {
    return IMPORTED_KEY_ARNS.map((arn, index) => Key.fromKeyArn(stack, `ImportedKey${index}`, arn));
}

function createWiredFixture(): CrawlioFixture {
    return createFixture((stack: Stack) => ({
        eventBuses: importEventBuses(stack),
        dataEncryptionKeys: [...importDataEncryptionKeys(stack), new Key(stack, 'StackKey')]
    }));
}

function createFullyWiredFixture(): CrawlioFixture {
    const fixture = createFixture((stack: Stack) => ({
        eventBuses: importEventBuses(stack),
        dataEncryptionKeys: importDataEncryptionKeys(stack),
        alarmTopic: new Topic(stack, 'AlarmTopic')
    }));
    fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
    fixture.crawlio.subscribeTo(new Topic(fixture.stack, 'SourceTopic'));

    return fixture;
}

function environmentOf(resources: CrawlioResources, handler: string): JsonObject {
    return resources.environmentOf(resources.functionHandledBy(handler));
}

function roleOfStateMachine(fixture: CrawlioFixture, stateMachineArn: string): TemplateResource {
    return fixture.resources.roleOf(fixture.resourceFor(stateMachineArn));
}

function allowedFor(fixture: CrawlioFixture, handler: string): PolicyStatements {
    return fixture.resources.permissionsOfFunction(handler).allowed;
}

function eventBusArnsOf(fixture: CrawlioFixture): string[] {
    return sortedUnique(fixture.grantsOf().eventBuses);
}

function notificationRulesOf(resources: CrawlioResources): string[] {
    return resources.notificationRulesOf(resources.only('Custom::S3BucketNotifications'));
}

describe('Crawlio', () => {
    describe('queues', () => {
        const QUEUES = [
            { name: 'ingest queue', find: (resources: CrawlioResources) => resources.ingestQueue() },
            { name: 'dead-letter queue', find: (resources: CrawlioResources) => resources.deadLetterQueue() }
        ];

        it('creates exactly an ingest queue, its dead-letter queue and a schedule dead-letter queue', () => {
            const { template } = createFixture();

            template.resourceCountIs('AWS::SQS::Queue', 3);
        });

        it('encrypts every queue with an SQS-managed key', () => {
            const { template } = createFixture();

            template.allResourcesProperties('AWS::SQS::Queue', { SqsManagedSseEnabled: true });
        });

        it('dead-letters an ingest message after ten failed receives', () => {
            const { resources } = createFixture();

            expect(resources.ingestQueue().properties).toMatchObject({
                RedrivePolicy: {
                    maxReceiveCount: 10,
                    deadLetterTargetArn: resources.arnOf(resources.deadLetterQueue())
                }
            });
        });

        it.each(QUEUES)('denies every action over insecure transport on the $name', ({ find }) => {
            const { resources } = createFixture();

            const insecureTransportDenials = resources
                .queuePolicyStatements(find(resources))
                .denied.where((statement) => statement.conditionValues('Bool', 'aws:SecureTransport').includes('false'));

            expect(insecureTransportDenials.actions).toContain('sqs:*');
        });
    });

    describe('functions', () => {
        it.each(CRAWLIO_FUNCTIONS)('runs the $name function on Python 3.14 for arm64', ({ handler }) => {
            const { resources } = createFixture();

            expect(resources.functionHandledBy(handler).properties).toMatchObject({
                Runtime: 'python3.14',
                Architectures: ['arm64']
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function 1024 MB by default', ({ handler }) => {
            const { resources } = createFixture();

            expect(resources.functionHandledBy(handler).properties).toMatchObject({ MemorySize: 1024 });
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function the requested memory size', ({ handler }) => {
            const { resources } = createFixture({ memorySize: 2048 });

            expect(resources.functionHandledBy(handler).properties).toMatchObject({ MemorySize: 2048 });
        });

        it.each(CRAWLIO_FUNCTIONS)('stops the $name function before the 15 minute Lambda limit', ({ handler }) => {
            const { resources } = createFixture();

            const timeout = asNumber(resources.functionHandledBy(handler).properties.Timeout);

            expect(timeout).toBeGreaterThan(0);
            expect(timeout).toBeLessThanOrEqual(900);
        });

        it.each(CRAWLIO_FUNCTIONS)('does not reserve concurrency for the $name function', ({ handler }) => {
            const { resources } = createFixture();

            expect(resources.functionHandledBy(handler).properties).not.toHaveProperty('ReservedConcurrentExecutions');
        });

        it.each(CRAWLIO_FUNCTIONS)('logs the $name function to a log group kept for one month', ({ handler }) => {
            const { resources } = createFixture();

            const logGroup = resources.logGroupOf(resources.functionHandledBy(handler));

            expect(logGroup.type).toBe('AWS::Logs::LogGroup');
            expect(logGroup.properties).toMatchObject({ RetentionInDays: 30 });
        });

        it('gives every function its own log group', () => {
            const { resources } = createFixture();

            const logGroups = CRAWLIO_FUNCTIONS.map(({ handler }) => resources.logGroupOf(resources.functionHandledBy(handler)).logicalId);

            expect(sortedUnique(logGroups)).toHaveLength(CRAWLIO_FUNCTIONS.length);
        });

        it('gives every function its own role', () => {
            const { resources } = createFixture();

            const roles = CRAWLIO_FUNCTIONS.map(({ handler }) => resources.roleOf(resources.functionHandledBy(handler)).logicalId);

            expect(sortedUnique(roles)).toHaveLength(CRAWLIO_FUNCTIONS.length);
        });
    });

    describe('function environment', () => {
        it.each(CRAWLIO_FUNCTIONS)('tells the $name function where its config document lives', ({ handler }) => {
            const { resources } = createFixture();

            expect(environmentOf(resources, handler)).toMatchObject({
                CRAWLIO_CONFIG_URI: `s3://${CONFIG_BUCKET_NAME}/${CONFIG_KEY}`
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function the state and objects tables', ({ handler }) => {
            const fixture = createFixture();
            const { stateTable, objectsTable } = fixture.state;

            expect(environmentOf(fixture.resources, handler)).toMatchObject({
                CRAWLIO_STATE_TABLE: fixture.reference(stateTable.tableName),
                CRAWLIO_OBJECTS_TABLE: fixture.reference(objectsTable.tableName)
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('archives for the $name function under the crawlio prefix of the archive bucket', ({ handler }) => {
            const { resources } = createFixture();

            expect(environmentOf(resources, handler)).toMatchObject({
                CRAWLIO_ARCHIVE_URI: `s3://${ARCHIVE_BUCKET_NAME}/${ARCHIVE_PREFIX}`
            });
        });

        it.each(CRAWLIO_FUNCTIONS)('lets the $name function change the catalog by default', ({ handler }) => {
            const { resources } = createFixture();

            expect(environmentOf(resources, handler)).toMatchObject({ CRAWLIO_DRY_RUN: 'false' });
        });

        it.each(CRAWLIO_FUNCTIONS)('puts the $name function in dry-run mode when asked', ({ handler }) => {
            const { resources } = createFixture({ dryRun: true });

            expect(environmentOf(resources, handler)).toMatchObject({ CRAWLIO_DRY_RUN: 'true' });
        });

        it.each(CRAWLIO_FUNCTIONS)('logs the $name function at INFO by default', ({ handler }) => {
            const { resources } = createFixture();

            expect(environmentOf(resources, handler)).toMatchObject({ CRAWLIO_LOG_LEVEL: 'INFO' });
        });

        it.each(CRAWLIO_FUNCTIONS)('logs the $name function at the requested level', ({ handler }) => {
            const { resources } = createFixture({ logLevel: 'DEBUG' });

            expect(environmentOf(resources, handler)).toMatchObject({ CRAWLIO_LOG_LEVEL: 'DEBUG' });
        });

        describe.each(FIXTURE_CONFIGURATIONS)('with $name', ({ create }) => {
            it.each(CRAWLIO_FUNCTIONS)('gives the $name function exactly the runtime variables', ({ handler }) => {
                const { resources } = create();

                expect(Object.keys(environmentOf(resources, handler)).sort()).toEqual(RUNTIME_ENVIRONMENT_VARIABLES);
            });

            it.each(CRAWLIO_FUNCTIONS)('keeps the name of an event bus from the $name function', ({ handler }) => {
                const { resources } = create();

                expect(environmentOf(resources, handler)).not.toHaveProperty('CRAWLIO_EVENT_BUS_NAME');
            });
        });
    });

    describe('ingest event source', () => {
        it('reads the ingest queue with the ingest function', () => {
            const { template, resources } = createFixture();

            template.resourceCountIs('AWS::Lambda::EventSourceMapping', 1);
            template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                EventSourceArn: resources.arnOf(resources.ingestQueue()),
                FunctionName: { Ref: resources.functionHandledBy(INGEST_HANDLER).logicalId }
            });
        });

        it('reports failed messages individually', () => {
            const { template } = createFixture();

            template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                FunctionResponseTypes: ['ReportBatchItemFailures']
            });
        });

        it('receives ten messages per batch', () => {
            const { template } = createFixture();

            template.hasResourceProperties('AWS::Lambda::EventSourceMapping', { BatchSize: 10 });
        });

        it('runs at most ten ingest invocations at once by default', () => {
            const { template } = createFixture();

            template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                ScalingConfig: { MaximumConcurrency: 10 }
            });
        });

        it.each([2, 25, 1000])('runs at most %i ingest invocations at once when asked', (maximumConcurrency) => {
            const { template } = createFixture({ maximumConcurrency });

            template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                ScalingConfig: { MaximumConcurrency: maximumConcurrency }
            });
        });

        it.each(['sqs:ReceiveMessage', 'sqs:DeleteMessage'])('lets the ingest function call %s on the ingest queue', (action) => {
            const { resources } = createFixture();
            const ingestRole = resources.roleOf(resources.functionHandledBy(INGEST_HANDLER));

            const permitted = resources.statementsOf(ingestRole).allowed.granting(action);

            expect(permitted.resources).toContain(canonicalForm(resources.arnOf(resources.ingestQueue())));
        });
    });

    describe('input validation', () => {
        it.each([1, 1001, 2.5])('rejects a maximumConcurrency of %p', (maximumConcurrency) => {
            expect(() => createFixture({ maximumConcurrency })).toThrow(/maximumConcurrency/);
        });

        it('rejects a catalog without databases', () => {
            expect(() => createFixture({ catalog: { databases: []}})).toThrow(/databases/);
        });

        it('rejects a crawlio without data locations', () => {
            expect(() => createFixture({ dataLocations: []})).toThrow(/dataLocations/);
        });
    });

    describe('runtime permissions', () => {
        describe('policy attachment', () => {
            it('defines no customer-managed policy beyond the overflow policies CDK splits off', () => {
                const { resources } = createWiredFixture();

                const sharedPolicies = resources
                    .ofType('AWS::IAM::ManagedPolicy')
                    .filter((policy) => !policy.logicalId.includes(OVERFLOW_POLICY_MARKER));

                expect(sharedPolicies.map((policy) => policy.logicalId)).toEqual([]);
            });

            it.each(CRAWLIO_FUNCTIONS)('attaches only the basic execution policy by ARN to the role of the $name function', ({ handler }) => {
                const { resources } = createFixture();

                const permissions = resources.permissionsOfFunction(handler);

                expect(permissions.managedPolicyArns).toEqual([BASIC_EXECUTION_POLICY_ARN]);
                expect(permissions.nonOverflowManagedPolicies).toEqual([]);
            });

            it('gives every function role a default policy of its own', () => {
                const { resources } = createFixture();

                const policyOwners = CRAWLIO_FUNCTIONS.flatMap(({ handler }) =>
                    resources.permissionsOfFunction(handler).defaultPolicies.map((policy) => policy.logicalId)
                );

                expect(policyOwners).toHaveLength(CRAWLIO_FUNCTIONS.length);
                expect(sortedUnique(policyOwners)).toHaveLength(CRAWLIO_FUNCTIONS.length);
            });
        });

        describe('permission matrix', () => {
            describe.each(FIXTURE_CONFIGURATIONS)('with $name', ({ create }) => {
                it.each(CRAWLIO_FUNCTIONS)('allows the $name function exactly its own actions on exactly its own resources', ({ name, handler }) => {
                    const fixture = create();

                    const allowed = allowedFor(fixture, handler);

                    expect(allowed.resourcesByAction).toEqual(fixture.grantsOf().allowedFor(name));
                });
            });
        });

        describe('glue', () => {
            it.each(GLUE_ACCESS)('allows the $name function exactly its glue actions', ({ handler, actions }) => {
                const { resources } = createFixture();

                const glueGrants = resources.permissionsOfFunction(handler).allowed.servicing('glue');

                expect(glueGrants.actions).toEqual(sortedUnique(actions));
            });

            it.each(GLUE_ACCESS)(
                'scopes glue access of the $name function to the catalog and to the configured databases and their tables',
                ({ handler }) => {
                    const fixture = createFixture();

                    const glueGrants = allowedFor(fixture, handler).servicing('glue');

                    expect(glueGrants.resources).toEqual(sortedUnique(fixture.grantsOf().glueResources));
                }
            );

            it.each(GLUE_ACCESS)('scopes glue access of the $name function to the databases it is configured with', ({ handler }) => {
                const fixture = createFixture({ catalog: { databases: [{ name: 'example_lake', tables: ['inventory']}]}});

                const glueGrants = allowedFor(fixture, handler).servicing('glue');

                expect(glueGrants.resources).toHaveLength(3);
                expect(glueGrants.resources.join(' ')).not.toContain('example_lake_shadow');
            });

            it('allows the list_tables function no glue action', () => {
                const fixture = createFixture();

                const glueGrants = allowedFor(fixture, LIST_TABLES_HANDLER).servicing('glue');

                expect(glueGrants.size).toBe(0);
            });

            it.each(CRAWLIO_FUNCTIONS)('explicitly denies deleting tables and databases to the $name function', ({ handler }) => {
                const { resources } = createFixture();

                const denials = resources.permissionsOfFunction(handler).denied;

                expect(denials.size).toBe(1);
                expect(denials.actions).toEqual(sortedUnique(GLUE_DENIED_ACTIONS));
                expect(denials.resources).toEqual(['*']);
            });
        });

        describe('s3', () => {
            it.each(DATA_PROCESSING_FUNCTIONS)(
                'lets the $name function read the config object, the data prefixes and the archive prefix',
                ({ handler }) => {
                    const fixture = createFixture();
                    const grants = fixture.grantsOf();

                    const readable = allowedFor(fixture, handler).granting('s3:GetObject');

                    expect(readable.resources).toEqual(sortedUnique([grants.configObject, ...grants.dataObjects, grants.archiveObjects]));
                }
            );

            it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function write only under the archive prefix', ({ handler }) => {
                const fixture = createFixture();

                const writable = allowedFor(fixture, handler).granting('s3:PutObject');

                expect(writable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${ARCHIVE_PREFIX}*`))]);
            });

            it.each(DATA_FREE_FUNCTIONS)('lets the $name function read only the config object', ({ handler }) => {
                const fixture = createFixture();

                const readable = allowedFor(fixture, handler).granting('s3:GetObject');

                expect(readable.resources).toEqual([fixture.grantsOf().configObject]);
            });

            it('lets the plan_table function write only plan files under the archive reconcile prefix', () => {
                const fixture = createFixture();

                const writable = allowedFor(fixture, PLAN_TABLE_HANDLER).granting('s3:PutObject');

                expect(writable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`))]);
            });

            it('keeps the list_tables function from writing to S3', () => {
                const { resources } = createFixture();

                const s3Grants = resources.permissionsOfFunction(LIST_TABLES_HANDLER).allowed.servicing('s3');

                expect(s3Grants.actions).toEqual(['s3:GetObject']);
            });

            it.each(DATA_PROCESSING_FUNCTIONS)('allows the $name function exactly get, get version, put and list on s3', ({ handler }) => {
                const { resources } = createFixture();

                const s3Grants = resources.permissionsOfFunction(handler).allowed.servicing('s3');

                expect(s3Grants.actions).toEqual(DATA_PROCESSING_S3_ACTIONS);
            });

            it('allows the plan_table function exactly get, put and list on s3', () => {
                const { resources } = createFixture();

                const s3Grants = resources.permissionsOfFunction(PLAN_TABLE_HANDLER).allowed.servicing('s3');

                expect(s3Grants.actions).toEqual(PLAN_TABLE_S3_ACTIONS);
            });

            it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function read object versions under the data prefixes only', ({ handler }) => {
                const fixture = createFixture();
                const grants = fixture.grantsOf();

                const versionReadable = allowedFor(fixture, handler).granting('s3:GetObjectVersion');

                expect(versionReadable.resources).toEqual(sortedUnique(grants.dataObjects));
                expect(versionReadable.resources).not.toContain(grants.configObject);
                expect(versionReadable.resources).not.toContain(grants.archiveObjects);
            });

            it.each(DATA_FREE_FUNCTIONS)('keeps the $name function from reading object versions', ({ handler }) => {
                const fixture = createFixture();

                const versionReadable = allowedFor(fixture, handler).granting('s3:GetObjectVersion');

                expect(versionReadable.size).toBe(0);
            });

            it.each(BUCKET_LISTING_FUNCTIONS)('lets the $name function list each data bucket only under its prefixes and their wildcard forms', ({ handler }) => {
                const fixture = createFixture();

                const listing = allowedFor(fixture, handler).granting('s3:ListBucket');

                expect(listing.resources).toEqual(sortedUnique(fixture.grantsOf().dataBuckets));
                expect(listing.conditionValuesByResource('StringLike', 's3:prefix')).toEqual(fixture.grantsOf().listedPrefixesByBucket);
                expect(listing.where((statement) => statement.conditionValues('StringLike', 's3:prefix').length === 0).size).toBe(0);
            });

            it('lets the list_tables function list no bucket', () => {
                const fixture = createFixture();

                const listing = allowedFor(fixture, LIST_TABLES_HANDLER).granting('s3:ListBucket');

                expect(listing.size).toBe(0);
            });
        });

        describe('dynamodb', () => {
            it.each(DATA_PROCESSING_FUNCTIONS)(
                'lets the $name function read and write the state table, its indexes and the objects table',
                ({ handler }) => {
                    const fixture = createFixture();

                    const dynamoGrants = allowedFor(fixture, handler).servicing('dynamodb');

                    expect(dynamoGrants.actions).toEqual(sortedUnique(STATE_READ_WRITE_ACTIONS));
                    expect(dynamoGrants.resources).toEqual(fixture.stateTablesOf());
                }
            );

            it('lets the plan_table function only get items of the state table, without its indexes', () => {
                const fixture = createFixture();
                const { stateTableArn } = fixture.grantsOf();

                const dynamoGrants = allowedFor(fixture, PLAN_TABLE_HANDLER).servicing('dynamodb');

                expect(dynamoGrants.actions).toEqual(sortedUnique(STATE_READ_ACTIONS));
                expect(dynamoGrants.resources).toEqual([stateTableArn]);
            });

            it('lets the list_tables function use no dynamodb table', () => {
                const fixture = createFixture();

                const dynamoGrants = allowedFor(fixture, LIST_TABLES_HANDLER).servicing('dynamodb');

                expect(dynamoGrants.size).toBe(0);
            });

            it.each(CRAWLIO_FUNCTIONS)('allows the $name function no wildcard dynamodb action', ({ handler }) => {
                const { resources } = createFixture();

                const dynamoGrants = resources.permissionsOfFunction(handler).allowed.servicing('dynamodb');

                expect(dynamoGrants.actions.filter((action) => action.includes('*'))).toEqual([]);
            });
        });

        describe('kms', () => {
            const KEY_CONFIGURATIONS = [
                { name: 'imported keys', count: 2, keys: (stack: Stack) => importDataEncryptionKeys(stack) },
                { name: 'a single imported key', count: 1, keys: (stack: Stack) => importDataEncryptionKeys(stack).slice(0, 1) },
                { name: 'a key created in the stack', count: 1, keys: (stack: Stack) => [new Key(stack, 'StackKey')]},
                {
                    name: 'imported and created keys',
                    count: 3,
                    keys: (stack: Stack) => [...importDataEncryptionKeys(stack), new Key(stack, 'StackKey')]
                }
            ];

            describe.each(KEY_CONFIGURATIONS)('with $name', ({ keys, count }) => {
                it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function decrypt with exactly those keys', ({ handler }) => {
                    const fixture = createFixture((stack: Stack) => ({ dataEncryptionKeys: keys(stack) }));

                    const decryption = allowedFor(fixture, handler).servicing('kms');

                    expect(decryption.actions).toEqual(['kms:Decrypt']);
                    expect(decryption.resources).toEqual(sortedUnique(fixture.grantsOf().dataEncryptionKeys));
                    expect(decryption.resources).toHaveLength(count);
                });

                it.each(DATA_FREE_FUNCTIONS)('lets the $name function use no key', ({ handler }) => {
                    const fixture = createFixture((stack: Stack) => ({ dataEncryptionKeys: keys(stack) }));

                    const keyGrants = allowedFor(fixture, handler).servicing('kms');

                    expect(keyGrants.size).toBe(0);
                });
            });

            it.each([
                { name: 'omitted', overrides: {}},
                { name: 'empty', overrides: { dataEncryptionKeys: []}}
            ])('lets no function use a key when the data encryption keys are $name', ({ overrides }) => {
                const { resources } = createFixture(overrides);

                const keyGrants = CRAWLIO_FUNCTIONS.flatMap(
                    ({ handler }) => resources.permissionsOfFunction(handler).statements.servicing('kms').all
                );

                expect(keyGrants).toEqual([]);
            });
        });

        describe('eventbridge', () => {
            it.each(DATA_PROCESSING_FUNCTIONS)('lets the $name function put events on each provided event bus', ({ handler }) => {
                const fixture = createFixture((stack: Stack) => ({ eventBuses: importEventBuses(stack) }));

                const publishing = allowedFor(fixture, handler).servicing('events');

                expect(publishing.actions).toEqual(['events:PutEvents']);
                expect(publishing.resources).toEqual(eventBusArnsOf(fixture));
            });

            it.each(DATA_FREE_FUNCTIONS)('lets the $name function publish no events', ({ handler }) => {
                const fixture = createFixture((stack: Stack) => ({ eventBuses: importEventBuses(stack) }));

                const publishing = allowedFor(fixture, handler).servicing('events');

                expect(publishing.size).toBe(0);
            });

            it.each(CRAWLIO_FUNCTIONS)('allows the $name function no event publishing without event buses', ({ handler }) => {
                const { resources } = createFixture();

                const publishing = resources.permissionsOfFunction(handler).statements.servicing('events');

                expect(publishing.size).toBe(0);
            });
        });

        describe('sqs', () => {
            it('lets the ingest function consume exactly the ingest queue', () => {
                const fixture = createFixture();

                const queueGrants = allowedFor(fixture, INGEST_HANDLER).servicing('sqs');

                expect(queueGrants.actions).toEqual(sortedUnique(INGEST_QUEUE_CONSUME_ACTIONS));
                expect(queueGrants.resources).toEqual([canonicalForm(fixture.resources.arnOf(fixture.resources.ingestQueue()))]);
            });

            it.each(CRAWLIO_FUNCTIONS.filter(({ name }) => name !== 'ingest'))('lets the $name function use no queue', ({ handler }) => {
                const { resources } = createFixture();

                const queueGrants = resources.permissionsOfFunction(handler).statements.servicing('sqs');

                expect(queueGrants.size).toBe(0);
            });
        });

        describe('across the whole template', () => {
            it.each(NEVER_GRANTED_ACTIONS)('never mentions %s', (action) => {
                const { resources } = createFullyWiredFixture();

                const statements = resources.allStatements();

                expect(statements.actions).not.toContain(action);
                expect(statements.granting(action).size).toBe(0);
            });

            it.each(GLUE_DENIED_ACTIONS)('never allows %s', (action) => {
                const { resources } = createFullyWiredFixture();

                const grants = resources.allStatements().allowed.granting(action);

                expect(grants.size).toBe(0);
            });

            it.each(['glue:*', 's3:*', 'dynamodb:*', '*'])('never allows the action pattern %s', (action) => {
                const { resources } = createFullyWiredFixture();

                const allowedActions = resources.allStatements().allowed.actions;

                expect(allowedActions).not.toContain(action);
            });

            it('never allows glue access on every resource', () => {
                const { resources } = createFullyWiredFixture();

                const glueGrants = resources.allStatements().allowed.servicing('glue');

                expect(glueGrants.resources).not.toContain('*');
            });
        });
    });

    describe('reconcile workflows', () => {
        it('creates exactly two state machines', () => {
            const { template } = createFixture();

            template.resourceCountIs('AWS::StepFunctions::StateMachine', 2);
        });

        describe('ReconcileTable', () => {
            it('is a standard state machine', () => {
                const fixture = createFixture();

                const stateMachine = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

                expect(stateMachine.properties).toMatchObject({ StateMachineType: 'STANDARD' });
            });

            it('starts by invoking the plan_table function with its own input', () => {
                const fixture = createFixture();

                const planTask = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine).startState;

                expect(isLambdaInvocation(planTask)).toBe(true);
                expect(invokedFunctionIdOf(planTask)).toBe(fixture.resources.functionHandledBy(PLAN_TABLE_HANDLER).logicalId);
                expect(planTask.Parameters).toMatchObject({ 'Payload.$': '$' });
            });

            it('hands only the function payload on from the plan_table task', () => {
                const fixture = createFixture();

                const planTask = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine).startState;

                expect(planTask.OutputPath).toBe('$.Payload');
            });

            it('continues with a distributed map after planning', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);

                const planMap = definition.stateAfter(definition.startState);

                expect(planMap.Type).toBe('Map');
                expect(planMap.ItemProcessor?.ProcessorConfig?.Mode).toBe('DISTRIBUTED');
            });

            it('reads the plan file named by the plan_table output from S3 as JSON', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);

                const planMap = definition.stateAfter(definition.startState);

                expect(planMap.ItemReader?.Resource).toMatch(S3_GET_OBJECT_RESOURCE);
                expect(planMap.ItemReader?.ReaderConfig).toMatchObject({ InputType: 'JSON' });
                expect(planMap.ItemReader?.Parameters).toEqual({ 'Bucket.$': '$.bucket', 'Key.$': '$.key' });
            });

            it('applies five plan items at once by default', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);

                const planMap = definition.stateAfter(definition.startState);

                expect(planMap.MaxConcurrency).toBe(5);
            });

            it('applies as many plan items at once as reconcileItemConcurrency allows', () => {
                const fixture = createFixture({ reconcileItemConcurrency: 25 });
                const definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);

                const planMap = definition.stateAfter(definition.startState);

                expect(planMap.MaxConcurrency).toBe(25);
            });

            it('applies each plan item by invoking the apply_partition function with the item', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);
                const planMap = definition.stateAfter(definition.startState);

                const applyTask = itemProcessorStartOf(planMap);

                expect(isLambdaInvocation(applyTask)).toBe(true);
                expect(invokedFunctionIdOf(applyTask)).toBe(fixture.resources.functionHandledBy(APPLY_PARTITION_HANDLER).logicalId);
                expect(applyTask.Parameters).toMatchObject({ 'Payload.$': '$' });
            });
        });

        describe('ReconcileAll', () => {
            it('is a standard state machine', () => {
                const fixture = createFixture();

                const stateMachine = fixture.resourceFor(fixture.crawlio.reconcileAllStateMachine.stateMachineArn);

                expect(stateMachine.properties).toMatchObject({ StateMachineType: 'STANDARD' });
            });

            it('starts by invoking the list_tables function with its own input', () => {
                const fixture = createFixture();

                const listTask = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine).startState;

                expect(isLambdaInvocation(listTask)).toBe(true);
                expect(invokedFunctionIdOf(listTask)).toBe(fixture.resources.functionHandledBy(LIST_TABLES_HANDLER).logicalId);
                expect(listTask.Parameters).toMatchObject({ 'Payload.$': '$' });
            });

            it('hands only the function payload on from the list_tables task', () => {
                const fixture = createFixture();

                const listTask = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine).startState;

                expect(listTask.OutputPath).toBe('$.Payload');
            });

            it('continues with an inline map over the listed tables', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);

                const tableMap = definition.stateAfter(definition.startState);

                expect(tableMap.Type).toBe('Map');
                expect(tableMap.ItemsPath).toBe('$.tables');
                expect(tableMap.ItemProcessor?.ProcessorConfig?.Mode ?? 'INLINE').toBe('INLINE');
            });

            it('reconciles two tables at a time by default', () => {
                const fixture = createFixture({ maximumConcurrency: 25 });
                const definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);

                const tableMap = definition.stateAfter(definition.startState);

                expect(tableMap.MaxConcurrency).toBe(2);
            });

            it('reconciles as many tables at a time as reconcileTableConcurrency allows', () => {
                const fixture = createFixture({ reconcileTableConcurrency: 7 });
                const definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);

                const tableMap = definition.stateAfter(definition.startState);

                expect(tableMap.MaxConcurrency).toBe(7);
            });

            it('discards the map results', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);

                const tableMap = definition.stateAfter(definition.startState);

                expect(tableMap.ResultPath).toBeNull();
            });

            it('runs a ReconcileTable execution for each table and waits for it to finish', () => {
                const fixture = createFixture();
                const definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);
                const tableMap = definition.stateAfter(definition.startState);

                const reconcileTask = itemProcessorStartOf(tableMap);

                expect(reconcileTask.Type).toBe('Task');
                expect(reconcileTask.Resource).toContain(START_EXECUTION_RESOURCE);
                expect(startedStateMachineIdOf(reconcileTask)).toBe(
                    fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn).logicalId
                );
                expect(reconcileTask.Parameters).toMatchObject({ 'Input.$': '$' });
            });
        });

        describe('permissions', () => {
            it('lets ReconcileTable read plan files under the archive reconcile prefix', () => {
                const fixture = createFixture();
                const role = roleOfStateMachine(fixture, fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

                const readable = fixture.resources.statementsOf(role).allowed.granting('s3:GetObject');

                expect(readable.resources).toContain(fixture.canonical(fixture.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`)));
            });

            it('keeps ReconcileTable from reading the whole archive bucket', () => {
                const fixture = createFixture();
                const role = roleOfStateMachine(fixture, fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

                const readable = fixture.resources.statementsOf(role).allowed.granting('s3:GetObject');

                expect(readable.resources).not.toContain(fixture.canonical(fixture.archiveBucket.arnForObjects('*')));
                expect(readable.resources).not.toContain('*');
            });

            it.each([PLAN_TABLE_HANDLER, APPLY_PARTITION_HANDLER, SUMMARIZE_RUN_HANDLER])('lets ReconcileTable invoke the %s function', (handler) => {
                const fixture = createFixture();
                const role = roleOfStateMachine(fixture, fixture.crawlio.reconcileTableStateMachine.stateMachineArn);
                const lambda = fixture.resources.functionHandledBy(handler);

                const invocable = fixture.resources.statementsOf(role).allowed.granting('lambda:InvokeFunction');

                expect(invocable.resources).toContain(canonicalForm(fixture.resources.arnOf(lambda)));
            });

            it('lets ReconcileAll start ReconcileTable executions', () => {
                const fixture = createFixture();
                const role = roleOfStateMachine(fixture, fixture.crawlio.reconcileAllStateMachine.stateMachineArn);

                const startable = fixture.resources.statementsOf(role).allowed.granting('states:StartExecution');

                expect(startable.resources).toContain(fixture.canonical(fixture.crawlio.reconcileTableStateMachine.stateMachineArn));
            });

            it('lets ReconcileAll invoke the list_tables function', () => {
                const fixture = createFixture();
                const role = roleOfStateMachine(fixture, fixture.crawlio.reconcileAllStateMachine.stateMachineArn);
                const lambda = fixture.resources.functionHandledBy(LIST_TABLES_HANDLER);

                const invocable = fixture.resources.statementsOf(role).allowed.granting('lambda:InvokeFunction');

                expect(invocable.resources).toContain(canonicalForm(fixture.resources.arnOf(lambda)));
            });
        });

        describe('schedule', () => {
            it('creates a single schedule rule', () => {
                const { template } = createFixture();

                template.resourceCountIs('AWS::Events::Rule', 1);
            });

            it('reconciles daily by default', () => {
                const { template } = createFixture();

                template.hasResourceProperties('AWS::Events::Rule', { ScheduleExpression: 'rate(1 day)' });
            });

            it('reconciles on the supplied schedule', () => {
                const { template } = createFixture({ reconcileSchedule: Schedule.cron({ hour: '3', minute: '0' }) });

                template.hasResourceProperties('AWS::Events::Rule', { ScheduleExpression: 'cron(0 3 * * ? *)' });
            });

            it('starts ReconcileAll applying recent changes', () => {
                const fixture = createFixture();

                fixture.template.hasResourceProperties('AWS::Events::Rule', {
                    Targets: [
                        Match.objectLike({
                            Arn: fixture.reference(fixture.crawlio.reconcileAllStateMachine.stateMachineArn),
                            Input: Match.serializedJson({ apply: true, scope: 'recent' })
                        })
                    ]
                });
            });
        });
    });

    describe('alarms', () => {
        it('creates exactly eleven alarms', () => {
            const { template } = createFixture();

            template.resourceCountIs('AWS::CloudWatch::Alarm', 11);
        });

        it('alarms on any breach and not on missing data', () => {
            const { template } = createFixture();

            template.allResourcesProperties('AWS::CloudWatch::Alarm', ALARM_BEHAVIOUR);
        });

        it('alarms when the dead-letter queue holds a visible message', () => {
            const { template, resources } = createFixture();

            template.hasResourceProperties('AWS::CloudWatch::Alarm', {
                ...ALARM_BEHAVIOUR,
                Namespace: 'AWS/SQS',
                MetricName: 'ApproximateNumberOfMessagesVisible',
                Threshold: 0,
                Dimensions: [{ Name: 'QueueName', Value: { 'Fn::GetAtt': [resources.deadLetterQueue().logicalId, 'QueueName']}}]
            });
        });

        it('alarms when the ingest function reports an error', () => {
            const { template, resources } = createFixture();

            template.hasResourceProperties('AWS::CloudWatch::Alarm', {
                ...ALARM_BEHAVIOUR,
                Namespace: 'AWS/Lambda',
                MetricName: 'Errors',
                Threshold: 0,
                Dimensions: [{ Name: 'FunctionName', Value: { Ref: resources.functionHandledBy(INGEST_HANDLER).logicalId }}]
            });
        });

        it('alarms when the oldest ingest message is older than 15 minutes', () => {
            const { template, resources } = createFixture();

            template.hasResourceProperties('AWS::CloudWatch::Alarm', {
                ...ALARM_BEHAVIOUR,
                Namespace: 'AWS/SQS',
                MetricName: 'ApproximateAgeOfOldestMessage',
                Threshold: Duration.minutes(15).toSeconds(),
                Dimensions: [{ Name: 'QueueName', Value: { 'Fn::GetAtt': [resources.ingestQueue().logicalId, 'QueueName']}}]
            });
        });

        describe.each([
            { name: 'ReconcileTable', find: (fixture: CrawlioFixture) => fixture.crawlio.reconcileTableStateMachine },
            { name: 'ReconcileAll', find: (fixture: CrawlioFixture) => fixture.crawlio.reconcileAllStateMachine }
        ])('on the $name state machine', ({ find }) => {
            it.each(STATE_MACHINE_FAILURE_METRICS)('alarms on any %s execution within five minutes', (metricName) => {
                const fixture = createFixture();

                fixture.template.hasResourceProperties('AWS::CloudWatch::Alarm', {
                    ...ALARM_BEHAVIOUR,
                    Namespace: 'AWS/States',
                    MetricName: metricName,
                    Statistic: 'Sum',
                    Period: Duration.minutes(5).toSeconds(),
                    EvaluationPeriods: 1,
                    Threshold: 0,
                    Dimensions: [{ Name: 'StateMachineArn', Value: fixture.reference(find(fixture).stateMachineArn) }]
                });
            });
        });

        it('notifies the alarm topic from every alarm', () => {
            const { template, resources } = createFixture((stack: Stack) => ({ alarmTopic: new Topic(stack, 'AlarmTopic') }));

            template.allResourcesProperties('AWS::CloudWatch::Alarm', {
                AlarmActions: [{ Ref: resources.only('AWS::SNS::Topic').logicalId }]
            });
        });

        it('notifies nobody when there is no alarm topic', () => {
            const { template } = createFixture();

            template.allResourcesProperties('AWS::CloudWatch::Alarm', { AlarmActions: Match.absent() });
        });
    });

    describe('receiveFrom', () => {
        it('notifies the ingest queue of creations, removals and lifecycle expirations under the prefix', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            const ingestQueueArn = canonicalForm(fixture.resources.arnOf(fixture.resources.ingestQueue()));

            const rules = notificationRulesOf(fixture.resources);

            expect(rules).toEqual(SOURCE_EVENTS.map((event) => `${event} prefix=lake/inventory/ ${ingestQueueArn}`).sort());
        });

        it('keeps each call filtered by its own prefix', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/rates/');
            const ingestQueueArn = canonicalForm(fixture.resources.arnOf(fixture.resources.ingestQueue()));

            const rules = notificationRulesOf(fixture.resources);

            expect(rules).toHaveLength(6);
            expect(rules).toEqual(
                ['lake/inventory/', 'lake/rates/']
                    .flatMap((prefix) => SOURCE_EVENTS.map((event) => `${event} prefix=${prefix} ${ingestQueueArn}`))
                    .sort()
            );
        });

        it('lets S3 send messages to the ingest queue only for events from that bucket and its account', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            const lakeBucketArn = fixture.canonical(fixture.lakeBucket.bucketArn);

            const s3Senders = s3SendersOf(fixture);

            expect(s3Senders.size).toBe(1);
            expect(s3Senders.all[0].grants('sqs:SendMessage')).toBe(true);
            expect(s3Senders.all[0].conditionsByOperator).toEqual(trustedSourceConditions(lakeBucketArn, ACCOUNT_ID_REFERENCE));
        });

        it('creates the bucket notifications only after the ingest queue policy that lets S3 send messages', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            const { resources } = fixture;

            const queuePolicies = resources.queuePoliciesOf(resources.ingestQueue());

            expect(queuePolicies).toHaveLength(1);
            expect(resources.dependenciesOf(resources.only('Custom::S3BucketNotifications'))).toContain(queuePolicies[0].logicalId);
        });
    });

    describe('subscribeTo', () => {
        it('subscribes the ingest queue to the topic with raw message delivery', () => {
            const fixture = createFixture();
            const topic = new Topic(fixture.stack, 'SourceTopic');
            fixture.crawlio.subscribeTo(topic);

            fixture.template.hasResourceProperties('AWS::SNS::Subscription', {
                Protocol: 'sqs',
                RawMessageDelivery: true,
                TopicArn: fixture.reference(topic.topicArn),
                Endpoint: fixture.resources.arnOf(fixture.resources.ingestQueue())
            });
        });

        it('lets SNS send messages to the ingest queue only for events from that topic', () => {
            const fixture = createFixture();
            const topic = new Topic(fixture.stack, 'SourceTopic');
            fixture.crawlio.subscribeTo(topic);

            const snsSenders = fixture.resources
                .queuePolicyStatements(fixture.resources.ingestQueue())
                .allowed.granting('sqs:SendMessage')
                .where((statement) => statement.principalServices.includes('sns.amazonaws.com'));

            expect(snsSenders.size).toBe(1);
            expect(snsSenders.all[0].conditionValuesUnderAnyOperator('aws:SourceArn')).toEqual([fixture.canonical(topic.topicArn)]);
        });
    });

    describe('exposed resources', () => {
        it('exposes the ingest queue that redrives to the dead-letter queue', () => {
            const fixture = createFixture();

            expect(fixture.resourceFor(fixture.crawlio.ingestQueue.queueArn)).toEqual(fixture.resources.ingestQueue());
        });

        it('exposes the dead-letter queue', () => {
            const fixture = createFixture();

            expect(fixture.resourceFor(fixture.crawlio.deadLetterQueue.queueArn)).toEqual(fixture.resources.deadLetterQueue());
        });

        it('exposes the ingest function', () => {
            const fixture = createFixture();

            expect(fixture.resourceFor(fixture.crawlio.ingestFunction.functionArn)).toEqual(
                fixture.resources.functionHandledBy(INGEST_HANDLER)
            );
        });

        it('exposes the ReconcileTable state machine as the one that plans and applies a table', () => {
            const fixture = createFixture();

            const planTask = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine).startState;

            expect(invokedFunctionIdOf(planTask)).toBe(fixture.resources.functionHandledBy(PLAN_TABLE_HANDLER).logicalId);
        });

        it('exposes the ReconcileAll state machine as the one that lists tables', () => {
            const fixture = createFixture();

            const listTask = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine).startState;

            expect(invokedFunctionIdOf(listTask)).toBe(fixture.resources.functionHandledBy(LIST_TABLES_HANDLER).logicalId);
        });

        it('exposes two different state machines', () => {
            const fixture = createFixture();

            const tableMachine = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);
            const allMachine = fixture.resourceFor(fixture.crawlio.reconcileAllStateMachine.stateMachineArn);

            expect(tableMachine.logicalId).not.toBe(allMachine.logicalId);
        });
    });
});
