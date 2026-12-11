import { Duration, Stack } from 'aws-cdk-lib';
import { EventBus, IEventBus, Schedule } from 'aws-cdk-lib/aws-events';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { IStateMachine } from 'aws-cdk-lib/aws-stepfunctions';
import { Crawlio, CrawlioLogLevel, CrawlioState } from '../lib';
import { ACCOUNT_ID_REFERENCE, ARCHIVE_PREFIX, GLUE_DENIED_ACTIONS, RECONCILE_PREFIX, SOURCE_EVENTS } from './support/CrawlioContract';
import {
    ARCHIVE_BUCKET_NAME,
    CrawlioFixture,
    LAKE_BUCKET_NAME,
    LAKE_PREFIXES,
    LANDING_BUCKET_NAME,
    LANDING_PREFIXES,
    createFixture
} from './support/CrawlioFixture';
import {
    APPLY_PARTITION_HANDLER,
    CRAWLIO_FUNCTIONS,
    CrawlioFunctionName,
    INGEST_HANDLER,
    LIST_TABLES_HANDLER,
    PLAN_TABLE_HANDLER,
    SUMMARIZE_RUN_HANDLER
} from './support/CrawlioFunctions';
import { RolePermissions } from './support/RolePermissions';
import { conditionsBySourceArn, s3SendersOf, trustedSourceConditions } from './support/S3Senders';
import { TemplateResource } from './support/TemplateResource';
import { AslState, invokedFunctionIdOf, itemProcessorStartOf, startedStateMachineIdOf } from './support/StateMachineDefinition';
import { asObject, asText, canonicalForm, logicalIdOf, sortedUnique } from './support/TemplateJson';

const LOG_LEVELS: readonly CrawlioLogLevel[] = ['DEBUG', 'INFO', 'WARNING', 'ERROR'];
const BUS_NAMES = ['crawlio-events', 'crawlio-audit-events', 'crawlio-archive-events'];
const KEY_ARNS = [
    'arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab',
    'arn:aws:kms:us-east-1:123456789012:key/9876fedc-ba98-7654-3210-fedcba987654'
];
const NON_INGEST_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ handler }) => handler !== INGEST_HANDLER);
const DATA_PROCESSING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'ingest' || name === 'apply_partition');
const CREATED_PER_CRAWLIO = [
    'AWS::SQS::Queue',
    'AWS::SQS::QueuePolicy',
    'AWS::IAM::Role',
    'AWS::IAM::Policy',
    'AWS::Lambda::Function',
    'AWS::Lambda::EventSourceMapping',
    'AWS::Logs::LogGroup',
    'AWS::StepFunctions::StateMachine',
    'AWS::Events::Rule',
    'AWS::CloudWatch::Alarm'
];

interface CrawlioWithState {
    readonly crawlio: Crawlio;
    readonly state: CrawlioState;
}

interface TwinCrawlios {
    readonly fixture: CrawlioFixture;
    readonly first: CrawlioWithState;
    readonly second: CrawlioWithState;
}

function importEventBuses(stack: Stack, names: readonly string[]): IEventBus[] {
    return names.map((name) => EventBus.fromEventBusName(stack, `Bus-${name}`, name));
}

function importDataEncryptionKeys(stack: Stack): IKey[] {
    return KEY_ARNS.map((arn, index) => Key.fromKeyArn(stack, `Key${index}`, arn));
}

function createFullyConnectedFixture(): CrawlioFixture {
    const fixture = createFixture((stack: Stack) => ({
        eventBuses: importEventBuses(stack, BUS_NAMES),
        dataEncryptionKeys: importDataEncryptionKeys(stack),
        alarmTopic: new Topic(stack, 'AlarmTopic')
    }));
    fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
    fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
    fixture.crawlio.subscribeTo(new Topic(fixture.stack, 'FirstSourceTopic'));
    fixture.crawlio.subscribeTo(new Topic(fixture.stack, 'SecondSourceTopic'));

    return fixture;
}

function createTwinsSharingState(): TwinCrawlios {
    const fixture = createFixture();
    const second = fixture.addCrawlio('Second');

    return {
        fixture,
        first: { crawlio: fixture.crawlio, state: fixture.state },
        second: { crawlio: second, state: fixture.state }
    };
}

function createTwinsWithOwnState(): TwinCrawlios {
    const fixture = createFixture();
    const ownState = new CrawlioState(fixture.stack, 'OwnState');
    const second = fixture.addCrawlio('Second', { state: ownState });

    return {
        fixture,
        first: { crawlio: fixture.crawlio, state: fixture.state },
        second: { crawlio: second, state: ownState }
    };
}

function invokedFunctionOf(fixture: CrawlioFixture, task: AslState): TemplateResource {
    return fixture.resources.referencedBy({ Ref: asText(invokedFunctionIdOf(task)) });
}

function functionsOf(fixture: CrawlioFixture, crawlio: Crawlio): TemplateResource[] {
    const listTask = fixture.definitionOf(crawlio.reconcileAllStateMachine).startState;
    const tableDefinition = fixture.definitionOf(crawlio.reconcileTableStateMachine);
    const planTask = tableDefinition.startState;
    const applyTask = itemProcessorStartOf(tableDefinition.stateAfter(planTask));

    return [
        fixture.resourceFor(crawlio.ingestFunction.functionArn),
        ...[listTask, planTask, applyTask].map((task) => invokedFunctionOf(fixture, task))
    ];
}

function permissionsOf(fixture: CrawlioFixture, crawlio: Crawlio, name: CrawlioFunctionName): RolePermissions {
    const index = CRAWLIO_FUNCTIONS.findIndex((spec) => spec.name === name);
    const lambda = functionsOf(fixture, crawlio)[index];

    return fixture.resources.permissionsOf(fixture.resources.roleOf(lambda));
}

function roleOfMachine(fixture: CrawlioFixture, stateMachine: IStateMachine): TemplateResource {
    return fixture.resources.roleOf(fixture.resourceFor(stateMachine.stateMachineArn));
}

function invocationTargetsOf(fixture: CrawlioFixture, handlers: readonly string[]): string[] {
    const functionArns = handlers.map((handler) =>
        canonicalForm(fixture.resources.arnOf(fixture.resources.functionHandledBy(handler)))
    );

    return sortedUnique(functionArns.flatMap((arn) => [arn, `${arn}:*`]));
}

function notificationRulesByBucket(fixture: CrawlioFixture): Record<string, string[]> {
    const { resources } = fixture;
    const notifications = resources.ofType('Custom::S3BucketNotifications');

    return Object.fromEntries(
        notifications.map((resource) => [asText(resource.properties.BucketName), resources.notificationRulesOf(resource)])
    );
}

function sourceRules(prefix: string, queueArn: string): string[] {
    return SOURCE_EVENTS.map((event) => `${event} prefix=${prefix} ${queueArn}`).sort();
}

describe('Crawlio edge cases', () => {
    describe('two crawlios in one stack', () => {
        it('creates a complete second set of resources', () => {
            const single = createFixture();
            const { fixture } = createTwinsSharingState();

            const counts = CREATED_PER_CRAWLIO.map((type) => fixture.resources.ofType(type).length);

            expect(counts).toEqual(CREATED_PER_CRAWLIO.map((type) => 2 * single.resources.ofType(type).length));
        });

        it('shares a single pair of state tables when given the same state', () => {
            const { fixture } = createTwinsSharingState();

            fixture.template.resourceCountIs('AWS::DynamoDB::Table', 2);
        });

        it('gives each crawlio its own ingest queue and dead-letter queue', () => {
            const { fixture, first, second } = createTwinsSharingState();
            const queues = [first, second].flatMap(({ crawlio }) => [crawlio.ingestQueue, crawlio.deadLetterQueue]);

            const logicalIds = queues.map((queue) => fixture.resourceFor(queue.queueArn).logicalId);

            expect(sortedUnique(logicalIds)).toHaveLength(4);
        });

        it('redrives each ingest queue to its own dead-letter queue', () => {
            const { fixture, first, second } = createTwinsSharingState();
            const crawlios = [first, second].map(({ crawlio }) => crawlio);

            const redriveTargets = crawlios.map(
                (crawlio) => asObject(fixture.resourceFor(crawlio.ingestQueue.queueArn).properties.RedrivePolicy).deadLetterTargetArn
            );

            expect(redriveTargets).toEqual(
                crawlios.map((crawlio) => fixture.resources.arnOf(fixture.resourceFor(crawlio.deadLetterQueue.queueArn)))
            );
        });

        it('gives every function of each crawlio a role policy of its own', () => {
            const { fixture, first, second } = createTwinsSharingState();
            const policiesOf = ({ crawlio }: CrawlioWithState): string[] =>
                CRAWLIO_FUNCTIONS.flatMap(({ name }) =>
                    permissionsOf(fixture, crawlio, name).defaultPolicies.map((policy) => policy.logicalId)
                );

            const [firstPolicies, secondPolicies] = [policiesOf(first), policiesOf(second)];

            expect(sortedUnique(firstPolicies)).toHaveLength(CRAWLIO_FUNCTIONS.length);
            expect(sortedUnique(secondPolicies)).toHaveLength(CRAWLIO_FUNCTIONS.length);
            expect(sortedUnique([...firstPolicies, ...secondPolicies])).toHaveLength(2 * CRAWLIO_FUNCTIONS.length);
        });

        it.each(CRAWLIO_FUNCTIONS)('grants the $name function of each crawlio exactly its own permissions', ({ name }) => {
            const { fixture, first, second } = createTwinsSharingState();

            for (const { crawlio } of [first, second]) {
                const allowed = permissionsOf(fixture, crawlio, name).allowed;

                expect(allowed.resourcesByAction).toEqual(fixture.grantsOf(crawlio).allowedFor(name));
            }
        });

        it('reads each ingest queue with the ingest function of the same crawlio', () => {
            const { fixture, first, second } = createTwinsSharingState();

            for (const { crawlio } of [first, second]) {
                fixture.template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
                    EventSourceArn: fixture.resources.arnOf(fixture.resourceFor(crawlio.ingestQueue.queueArn)),
                    FunctionName: { Ref: fixture.resourceFor(crawlio.ingestFunction.functionArn).logicalId }
                });
            }
        });

        it('starts the ReconcileTable of the same crawlio from each ReconcileAll', () => {
            const { fixture, first, second } = createTwinsSharingState();
            const crawlios = [first, second].map(({ crawlio }) => crawlio);

            const startedMachines = crawlios.map((crawlio) => {
                const definition = fixture.definitionOf(crawlio.reconcileAllStateMachine);
                const tableMap = definition.stateAfter(definition.startState);

                return startedStateMachineIdOf(itemProcessorStartOf(tableMap));
            });

            expect(startedMachines).toEqual(
                crawlios.map((crawlio) => fixture.resourceFor(crawlio.reconcileTableStateMachine.stateMachineArn).logicalId)
            );
        });

        it('schedules each ReconcileAll on a rule of its own', () => {
            const { fixture, first, second } = createTwinsSharingState();

            for (const { crawlio } of [first, second]) {
                fixture.template.hasResourceProperties('AWS::Events::Rule', {
                    Targets: [{ Arn: fixture.reference(crawlio.reconcileAllStateMachine.stateMachineArn) }]
                });
            }
        });

        describe.each(['first', 'second'] as const)('the %s crawlio with state of its own', (position) => {
            it('points all of its functions at its own state and objects tables', () => {
                const twins = createTwinsWithOwnState();
                const { fixture } = twins;
                const { crawlio, state } = twins[position];
                const functions = functionsOf(fixture, crawlio);

                const tables = functions.map((lambda) => {
                    const environment = fixture.resources.environmentOf(lambda);

                    return [environment.CRAWLIO_STATE_TABLE, environment.CRAWLIO_OBJECTS_TABLE];
                });

                expect(tables).toEqual(
                    functions.map(() => [fixture.reference(state.stateTable.tableName), fixture.reference(state.objectsTable.tableName)])
                );
            });

            it.each(DATA_PROCESSING_FUNCTIONS)('limits the state access of the $name function to its own tables', ({ name }) => {
                const twins = createTwinsWithOwnState();
                const { crawlio, state } = twins[position];

                const dynamoGrants = permissionsOf(twins.fixture, crawlio, name).allowed.servicing('dynamodb');

                expect(dynamoGrants.resources).toEqual(twins.fixture.stateTablesOf(state));
            });

            it('limits the state access of the plan_table function to the state table of its own state, without its indexes', () => {
                const twins = createTwinsWithOwnState();
                const { crawlio, state } = twins[position];

                const dynamoGrants = permissionsOf(twins.fixture, crawlio, 'plan_table').allowed.servicing('dynamodb');

                expect(dynamoGrants.resources).toEqual([twins.fixture.grantsOf(crawlio).stateTableArn]);
                expect(dynamoGrants.resources).not.toContain(twins.fixture.canonical(state.objectsTable.tableArn));
            });

            it('archives into the bucket its own state holds', () => {
                const twins = createTwinsWithOwnState();
                const { fixture } = twins;
                const { crawlio, state } = twins[position];
                const [ingestFunction] = functionsOf(fixture, crawlio);

                const environment = fixture.resources.environmentOf(ingestFunction);

                expect(canonicalForm(environment.CRAWLIO_ARCHIVE_URI)).toBe(
                    fixture.canonical(`s3://${state.archiveBucket.bucketName}/${ARCHIVE_PREFIX}`)
                );
            });

            it.each(DATA_PROCESSING_FUNCTIONS)(
                'lets the $name function write only under the archive prefix of the bucket its own state holds',
                ({ name }) => {
                    const twins = createTwinsWithOwnState();
                    const { fixture } = twins;
                    const { crawlio, state } = twins[position];

                    const writable = permissionsOf(fixture, crawlio, name).allowed.granting('s3:PutObject');

                    expect(writable.resources).toEqual([fixture.canonical(state.archiveBucket.arnForObjects(`${ARCHIVE_PREFIX}*`))]);
                }
            );

            it('lets the plan_table function write plan files only under the archive reconcile prefix of the bucket its own state holds', () => {
                const twins = createTwinsWithOwnState();
                const { fixture } = twins;
                const { crawlio, state } = twins[position];

                const writable = permissionsOf(fixture, crawlio, 'plan_table').allowed.granting('s3:PutObject');

                expect(writable.resources).toEqual([fixture.canonical(state.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`))]);
            });

            it('lets its ReconcileTable read plan files only from the bucket its own state holds', () => {
                const twins = createTwinsWithOwnState();
                const { fixture } = twins;
                const { crawlio, state } = twins[position];
                const role = roleOfMachine(fixture, crawlio.reconcileTableStateMachine);

                const readable = fixture.resources.statementsOf(role).allowed.granting('s3:GetObject');

                expect(readable.resources).toEqual([fixture.canonical(state.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`))]);
            });
        });
    });

    describe('maximumConcurrency', () => {
        it.each([Number.NaN, Number.POSITIVE_INFINITY, 0, -2])('rejects a maximumConcurrency of %p', (maximumConcurrency) => {
            expect(() => createFixture({ maximumConcurrency })).toThrow(/maximumConcurrency/);
        });
    });

    describe('event buses', () => {
        it('allows no event publishing with an empty list of event buses', () => {
            const { resources } = createFixture({ eventBuses: []});

            const publishing = resources.allStatements().granting('events:PutEvents');

            expect(publishing.size).toBe(0);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)(
            'lists several event buses in one statement of the $name function that allows only putting events',
            ({ handler }) => {
                const { resources } = createFixture((stack: Stack) => ({ eventBuses: importEventBuses(stack, BUS_NAMES) }));

                const publishing = resources.permissionsOfFunction(handler).allowed.servicing('events');

                expect(publishing.size).toBe(1);
                expect(publishing.actions).toEqual(['events:PutEvents']);
                expect(publishing.resources).toHaveLength(BUS_NAMES.length);
            }
        );

        it.each(DATA_PROCESSING_FUNCTIONS)('allows the $name function to put events on the default event bus', ({ handler }) => {
            const fixture = createFixture((stack: Stack) => ({ eventBuses: importEventBuses(stack, ['default']) }));

            const publishing = fixture.resources.permissionsOfFunction(handler).allowed.granting('events:PutEvents');

            expect(publishing.resources).toEqual([fixture.canonical(fixture.stack.formatArn({ service: 'events', resource: 'event-bus', resourceName: 'default' }))]);
        });

    });

    describe('data encryption keys', () => {
        it('grants kms access to no role other than the roles of the ingest and apply_partition functions', () => {
            const { resources } = createFullyConnectedFixture();

            const grantingRoles = resources
                .ofType('AWS::IAM::Role')
                .filter((role) => resources.statementsOf(role).servicing('kms').size > 0)
                .map((role) => role.logicalId);

            expect(grantingRoles.sort()).toEqual(
                DATA_PROCESSING_FUNCTIONS.map(({ handler }) => resources.roleOf(resources.functionHandledBy(handler)).logicalId).sort()
            );
        });
    });

    describe('log level', () => {
        it.each(LOG_LEVELS)('logs every function at %s when asked', (logLevel) => {
            const { resources } = createFixture({ logLevel });

            const levels = CRAWLIO_FUNCTIONS.map(({ handler }) =>
                resources.environmentOf(resources.functionHandledBy(handler)).CRAWLIO_LOG_LEVEL
            );

            expect(levels).toEqual(CRAWLIO_FUNCTIONS.map(() => logLevel));
        });
    });

    describe('reconcile schedule', () => {
        it.each([
            { schedule: Schedule.rate(Duration.hours(6)), expression: 'rate(6 hours)' },
            { schedule: Schedule.expression('cron(15 2 ? * MON *)'), expression: 'cron(15 2 ? * MON *)' }
        ])('reconciles on $expression as supplied', ({ schedule, expression }) => {
            const { template } = createFixture({ reconcileSchedule: schedule });

            template.hasResourceProperties('AWS::Events::Rule', { ScheduleExpression: expression });
        });
    });

    describe('data locations', () => {
        it('rejects a data location without prefixes', () => {
            const emptyLocation = (stack: Stack) => ({
                dataLocations: [{ bucket: Bucket.fromBucketName(stack, 'EmptyLocationBucket', 'example-empty'), prefixes: []}]
            });

            expect(() => createFixture(emptyLocation)).toThrow(/prefixes/);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)(
            'lets the $name function write only under the archive prefix when the archive bucket also holds data',
            ({ handler }) => {
                const fixture = createFixture((stack: Stack) => ({
                    dataLocations: [{ bucket: Bucket.fromBucketName(stack, 'SharedBucket', ARCHIVE_BUCKET_NAME), prefixes: ['lake/']}]
                }));

                const writable = fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:PutObject');

                expect(writable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${ARCHIVE_PREFIX}*`))]);
            }
        );

        it('lets the plan_table function write only plan files when the archive bucket also holds data', () => {
            const fixture = createFixture((stack: Stack) => ({
                dataLocations: [{ bucket: Bucket.fromBucketName(stack, 'SharedBucket', ARCHIVE_BUCKET_NAME), prefixes: ['lake/']}]
            }));

            const writable = fixture.resources.permissionsOfFunction(PLAN_TABLE_HANDLER).allowed.granting('s3:PutObject');

            expect(writable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`))]);
        });
    });

    describe('least privilege', () => {
        it('allows no wildcard action anywhere in the template', () => {
            const { resources } = createFullyConnectedFixture();

            const wildcardActions = resources.allStatements().allowed.actions.filter((action) => action.includes('*'));

            expect(wildcardActions).toEqual([]);
        });

        it('allows no action on every resource anywhere in the template', () => {
            const { resources } = createFullyConnectedFixture();

            expect(resources.allStatements().allowed.resources).not.toContain('*');
        });

        it('denies the glue deletions in exactly one statement per function role', () => {
            const { resources } = createFullyConnectedFixture();

            const glueDenials = CRAWLIO_FUNCTIONS.map(({ handler }) => resources.permissionsOfFunction(handler).denied.servicing('glue'));

            for (const denials of glueDenials) {
                expect(denials.size).toBe(1);
                expect(denials.actions).toEqual(sortedUnique(GLUE_DENIED_ACTIONS));
                expect(denials.resources).toEqual(['*']);
            }
        });

        it.each(CRAWLIO_FUNCTIONS)('gives the $name function no Step Functions permission', ({ handler }) => {
            const { resources } = createFullyConnectedFixture();
            const role = resources.roleOf(resources.functionHandledBy(handler));

            const stepFunctionsGrants = resources.statementsOf(role).servicing('states');

            expect(stepFunctionsGrants.size).toBe(0);
        });

        it.each(NON_INGEST_FUNCTIONS)('gives the $name function no SQS permission', ({ handler }) => {
            const { resources } = createFullyConnectedFixture();
            const role = resources.roleOf(resources.functionHandledBy(handler));

            const queueGrants = resources.statementsOf(role).servicing('sqs');

            expect(queueGrants.size).toBe(0);
        });

        it('lets the ingest function use only the ingest queue', () => {
            const { resources } = createFullyConnectedFixture();
            const role = resources.roleOf(resources.functionHandledBy(INGEST_HANDLER));

            const queueGrants = resources.statementsOf(role).servicing('sqs');

            expect(queueGrants.resources).toEqual([canonicalForm(resources.arnOf(resources.ingestQueue()))]);
        });

        it.each(['glue', 'dynamodb', 'sqs', 'sns'])('keeps both state machine roles away from %s', (service) => {
            const fixture = createFullyConnectedFixture();
            const { reconcileTableStateMachine, reconcileAllStateMachine } = fixture.crawlio;
            const roles = [reconcileTableStateMachine, reconcileAllStateMachine].map((machine) => roleOfMachine(fixture, machine));

            const grants = roles.flatMap((role) => fixture.resources.statementsOf(role).servicing(service).all);

            expect(grants).toHaveLength(0);
        });

        it('limits ReconcileTable to reading S3 objects under the archive reconcile prefix', () => {
            const fixture = createFullyConnectedFixture();
            const role = roleOfMachine(fixture, fixture.crawlio.reconcileTableStateMachine);

            const readable = fixture.resources.statementsOf(role).allowed.granting('s3:GetObject');

            expect(readable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`))]);
        });

        it('limits ReconcileTable to writing S3 objects under the archive reconcile results prefix', () => {
            const fixture = createFullyConnectedFixture();
            const role = roleOfMachine(fixture, fixture.crawlio.reconcileTableStateMachine);

            const writable = fixture.resources.statementsOf(role).allowed.granting('s3:PutObject');

            expect(writable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}results/*`))]);
        });

        it('keeps ReconcileTable from deleting S3 objects or acting on S3 with a wildcard', () => {
            const fixture = createFullyConnectedFixture();
            const role = roleOfMachine(fixture, fixture.crawlio.reconcileTableStateMachine);

            const s3Actions = fixture.resources.statementsOf(role).allowed.servicing('s3').actions;

            expect(s3Actions.filter((action) => action.includes('Delete') || action.includes('*'))).toEqual([]);
        });

        it('gives ReconcileAll no S3 permission', () => {
            const fixture = createFullyConnectedFixture();
            const role = roleOfMachine(fixture, fixture.crawlio.reconcileAllStateMachine);

            const s3Grants = fixture.resources.statementsOf(role).servicing('s3');

            expect(s3Grants.size).toBe(0);
        });

        it('lets ReconcileAll invoke only the list_tables function', () => {
            const fixture = createFullyConnectedFixture();
            const role = roleOfMachine(fixture, fixture.crawlio.reconcileAllStateMachine);

            const invocable = fixture.resources.statementsOf(role).allowed.granting('lambda:InvokeFunction');

            expect(invocable.resources).toEqual(invocationTargetsOf(fixture, [LIST_TABLES_HANDLER]));
        });

        it('lets ReconcileTable invoke only the plan_table, apply_partition and summarize_run functions', () => {
            const fixture = createFullyConnectedFixture();
            const role = roleOfMachine(fixture, fixture.crawlio.reconcileTableStateMachine);

            const invocable = fixture.resources.statementsOf(role).allowed.granting('lambda:InvokeFunction');

            expect(invocable.resources).toEqual(invocationTargetsOf(fixture, [PLAN_TABLE_HANDLER, APPLY_PARTITION_HANDLER, SUMMARIZE_RUN_HANDLER]));
        });

        it.each([
            { name: 'ReconcileTable', find: (fixture: CrawlioFixture) => fixture.crawlio.reconcileTableStateMachine },
            { name: 'ReconcileAll', find: (fixture: CrawlioFixture) => fixture.crawlio.reconcileAllStateMachine }
        ])('limits what $name may do in Step Functions to ReconcileTable executions', ({ find }) => {
            const fixture = createFullyConnectedFixture();
            const reconcileTable = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

            const targets = fixture.resources.statementsOf(roleOfMachine(fixture, find(fixture))).allowed.servicing('states').resources;

            expect(targets.length).toBeGreaterThan(0);
            expect(targets.filter((target) => !target.includes(reconcileTable.logicalId))).toEqual([]);
        });
    });

    describe('wiring', () => {
        it('gives the dead-letter queue no redrive policy of its own', () => {
            const { resources } = createFixture();

            expect(resources.deadLetterQueue().properties).not.toHaveProperty('RedrivePolicy');
        });

        it('maps only the ingest function to an event source', () => {
            const { resources } = createFullyConnectedFixture();

            const mappedFunctions = resources
                .ofType('AWS::Lambda::EventSourceMapping')
                .map((mapping) => logicalIdOf(mapping.properties.FunctionName));

            expect(mappedFunctions).toEqual([resources.functionHandledBy(INGEST_HANDLER).logicalId]);
        });

        it('hands each listed table to ReconcileTable exactly as list_tables returned it', () => {
            const fixture = createFixture();
            const definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);
            const tableMap = definition.stateAfter(definition.startState);

            const startTask = itemProcessorStartOf(tableMap);

            expect(tableMap.ItemSelector).toBeUndefined();
            expect(tableMap.Parameters).toBeUndefined();
            expect(startTask.Parameters).toMatchObject({ 'Input.$': '$' });
        });

        it('applies each plan item exactly as the plan file lists it', () => {
            const fixture = createFixture();
            const definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);
            const planMap = definition.stateAfter(definition.startState);

            expect(planMap.ItemSelector).toBeUndefined();
            expect(planMap.ItemBatcher).toBeUndefined();
            expect(planMap.Parameters).toBeUndefined();
        });
    });

    describe('several sources', () => {
        it('notifies the ingest queue from every bucket it receives from', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            fixture.crawlio.receiveFrom(fixture.landingBucket, 'landing/');
            const ingestQueueArn = canonicalForm(fixture.resources.arnOf(fixture.resources.ingestQueue()));

            const rulesByBucket = notificationRulesByBucket(fixture);

            expect(rulesByBucket).toEqual({
                [LAKE_BUCKET_NAME]: sourceRules('lake/inventory/', ingestQueueArn),
                [LANDING_BUCKET_NAME]: sourceRules('landing/', ingestQueueArn)
            });
        });

        it('lets S3 send messages to the ingest queue from every bucket it receives from, each in its own statement', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            fixture.crawlio.receiveFrom(fixture.landingBucket, 'landing/');

            const s3Senders = s3SendersOf(fixture);

            expect(s3Senders.size).toBe(2);
            expect(conditionsBySourceArn(s3Senders)).toEqual(
                Object.fromEntries(
                    [fixture.lakeBucket, fixture.landingBucket].map((bucket) => [
                        fixture.canonical(bucket.bucketArn),
                        trustedSourceConditions(fixture.canonical(bucket.bucketArn), ACCOUNT_ID_REFERENCE)
                    ])
                )
            );
        });

        it('lets S3 send messages from the bucket only once however many prefixes it receives from', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
            fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/rates/');

            const s3Senders = s3SendersOf(fixture);

            expect(s3Senders.all.map((statement) => statement.conditionsByOperator)).toEqual([
                trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), ACCOUNT_ID_REFERENCE)
            ]);
        });

        it('subscribes the ingest queue to every topic with raw message delivery', () => {
            const fixture = createFixture();
            const topics = [new Topic(fixture.stack, 'FirstTopic'), new Topic(fixture.stack, 'SecondTopic')];
            topics.forEach((topic) => fixture.crawlio.subscribeTo(topic));

            fixture.template.resourceCountIs('AWS::SNS::Subscription', topics.length);
            for (const topic of topics) {
                fixture.template.hasResourceProperties('AWS::SNS::Subscription', {
                    Protocol: 'sqs',
                    RawMessageDelivery: true,
                    TopicArn: fixture.reference(topic.topicArn),
                    Endpoint: fixture.resources.arnOf(fixture.resources.ingestQueue())
                });
            }
        });

        it('lets SNS send messages to the ingest queue from every topic it subscribes to', () => {
            const fixture = createFixture();
            const topics = [new Topic(fixture.stack, 'FirstTopic'), new Topic(fixture.stack, 'SecondTopic')];
            topics.forEach((topic) => fixture.crawlio.subscribeTo(topic));

            const snsSenders = fixture.resources
                .queuePolicyStatements(fixture.resources.ingestQueue())
                .allowed.granting('sqs:SendMessage')
                .where((statement) => statement.principalServices.includes('sns.amazonaws.com'));

            expect(sortedUnique(snsSenders.all.flatMap((statement) => statement.conditionValuesUnderAnyOperator('aws:SourceArn')))).toEqual(
                sortedUnique(topics.map((topic) => fixture.canonical(topic.topicArn)))
            );
        });
    });
});
