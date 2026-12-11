import { App, Token } from 'aws-cdk-lib';
import { CfnAlarm } from 'aws-cdk-lib/aws-cloudwatch';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { STEPFUNCTIONS_USE_DISTRIBUTED_MAP_RESULT_WRITER_V2 } from 'aws-cdk-lib/cx-api';
import { readFileSync } from 'fs';
import { join } from 'path';
import { Crawlio, CrawlioState } from '../lib';
import { ARCHIVE_PREFIX } from './support/CrawlioContract';
import { ARCHIVE_BUCKET_NAME, CrawlioFixture, FixtureOverrides, createFixture, createFixtureWithState } from './support/CrawlioFixture';
import { PolicyStatements } from './support/PolicyStatements';
import { ReconcileAllFlow, ReconcileTableFlow } from './support/ReconcileFlows';
import { AslState, isLambdaInvocation } from './support/StateMachineDefinition';
import { asObject, asText, canonicalForm, listOf } from './support/TemplateJson';
import { TemplateResource } from './support/TemplateResource';
import { messageThrownBy } from './support/ThrownMessage';

const TRANSIENT_ERRORS = ['Lambda.TooManyRequestsException', 'TransientError'];
const SERVICE_EXCEPTION_ERRORS = [
    'Lambda.AWSLambdaException',
    'Lambda.ClientExecutionTimeoutException',
    'Lambda.SdkClientException',
    'Lambda.ServiceException'
];
const SERVICE_EXCEPTION_RETRY_SETTINGS = { IntervalSeconds: 2, BackoffRate: 2, MaxAttempts: 6 };
const RESULTS_FOLDER = 'reconcile/results/';
const RESULT_WRITING_ACTIONS = ['s3:PutObject', 's3:ListMultipartUploadParts', 's3:AbortMultipartUpload'];
const FOLDER_NAMED_ARCHIVE_PREFIXES = ['reconcile/', 'reconcile/results/'];
const EVENT_BRIDGE_SERVICE = 'events.amazonaws.com';
const EXECUTION_FAILURE_METRICS = ['ExecutionsFailed', 'ExecutionsTimedOut', 'ExecutionsAborted'];
const METRICS_CATALOG_FILE = join(__dirname, '..', '..', 'code', 'lambda', 'crawlio', 'src', 'crawlio', 'application', 'metrics.py');
const UNRESOLVED_NUMBER = Token.asNumber({ Ref: 'TunedParameter' });

interface Tunable {
    readonly name: string;
    readonly setTo: (value: number) => FixtureOverrides;
}

interface PublishedMetric {
    readonly namespace: string;
    readonly name: string;
    readonly dimension: string;
}

const TUNABLES: readonly Tunable[] = [
    { name: 'reconcileItemConcurrency', setTo: (value) => ({ reconcileItemConcurrency: value }) },
    { name: 'reconcileTableConcurrency', setTo: (value) => ({ reconcileTableConcurrency: value }) },
    { name: 'reconcileToleratedFailurePercentage', setTo: (value) => ({ reconcileToleratedFailurePercentage: value }) }
];

function lambdaTasksOf(fixture: CrawlioFixture): AslState[] {
    const { reconcileAllStateMachine, reconcileTableStateMachine } = fixture.crawlio;

    return [reconcileAllStateMachine, reconcileTableStateMachine].flatMap((machine) => fixture.definitionOf(machine).allStates.filter(isLambdaInvocation));
}

function applyPlanItemsOf(fixture: CrawlioFixture, crawlio: Crawlio): AslState {
    const definition = fixture.definitionOf(crawlio.reconcileTableStateMachine);

    return definition.stateAfter(definition.startState);
}

function tableMapOf(fixture: CrawlioFixture, crawlio: Crawlio): AslState {
    const definition = fixture.definitionOf(crawlio.reconcileAllStateMachine);

    return definition.stateAfter(definition.startState);
}

function flowWithArchivePrefix(archivePrefix: string): ReconcileTableFlow {
    const fixture = createFixtureWithState(
        (stack) => new CrawlioState(stack, 'State', { archiveBucket: Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME), archivePrefix })
    );

    return new ReconcileTableFlow(fixture);
}

function reconcileTableStatements(fixture: CrawlioFixture): PolicyStatements {
    const stateMachine = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

    return fixture.resources.statementsOf(fixture.resources.roleOf(stateMachine));
}

function writableResourcesOf(fixture: CrawlioFixture): string[] {
    return reconcileTableStatements(fixture).allowed.granting('s3:PutObject').resources;
}

function resultsObjectsArnOf(fixture: CrawlioFixture, archivePrefix: string): string {
    return fixture.canonical(fixture.archiveBucket.arnForObjects(`${archivePrefix}${RESULTS_FOLDER}*`));
}

function constantIn(source: string, pattern: RegExp): string {
    const match = pattern.exec(source);
    if (match === null) {
        throw new Error(`The metric catalog has nothing that matches ${pattern}`);
    }

    return match[1];
}

function publishedPublishingMetric(): PublishedMetric {
    const catalog = readFileSync(METRICS_CATALOG_FILE, 'utf8');

    return {
        namespace: constantIn(catalog, /^METRIC_NAMESPACE = "([^"]+)"$/m),
        name: constantIn(catalog, /^\s+OLDEST_PUBLISHING_RECEIPT_AGE_SECONDS = "([^"]+)"$/m),
        dimension: constantIn(catalog, /^\s+OBJECTS_TABLE = "([^"]+)"$/m)
    };
}

function dimensionNamesOf({ properties }: TemplateResource): string[] {
    return listOf(properties.Dimensions).map((dimension) => asText(asObject(dimension).Name));
}

function watchedBy({ properties }: TemplateResource): string {
    const dimensions = listOf(properties.Dimensions)
        .map(asObject)
        .map((dimension) => `${asText(dimension.Name)}=${canonicalForm(dimension.Value)}`);

    return [properties.Namespace, properties.MetricName, ...dimensions].join(' ');
}

function alarmsOf(fixture: CrawlioFixture, crawlio: Crawlio): TemplateResource[] {
    return crawlio.node
        .findAll()
        .filter((construct): construct is CfnAlarm => construct instanceof CfnAlarm)
        .map((alarm) => fixture.resourceFor(alarm.ref));
}

function scheduleRuleOf(fixture: CrawlioFixture, crawlio: Crawlio): TemplateResource {
    const reconcileAllArn = fixture.canonical(crawlio.reconcileAllStateMachine.stateMachineArn);
    const matching = fixture.resources
        .ofType('AWS::Events::Rule')
        .filter(({ properties }) => listOf(properties.Targets).some((target) => canonicalForm(asObject(target).Arn) === reconcileAllArn));
    if (matching.length !== 1) {
        throw new Error(`Expected exactly one schedule rule for ${reconcileAllArn} but found ${matching.length}`);
    }

    return matching[0];
}

function scheduleDeadLetterQueueOf(fixture: CrawlioFixture, rule: TemplateResource): TemplateResource {
    const [target] = listOf(rule.properties.Targets);

    return fixture.resources.referencedBy(asObject(asObject(target).DeadLetterConfig).Arn);
}

function expectedWatchesOf(fixture: CrawlioFixture, crawlio: Crawlio): string[] {
    const scheduleQueue = scheduleDeadLetterQueueOf(fixture, scheduleRuleOf(fixture, crawlio));
    const executionsOf = (machine: Crawlio['reconcileTableStateMachine']): string[] =>
        EXECUTION_FAILURE_METRICS.map((metric) => `AWS/States ${metric} StateMachineArn=${fixture.canonical(machine.stateMachineArn)}`);

    return [
        `AWS/SQS ApproximateNumberOfMessagesVisible QueueName=${fixture.canonical(crawlio.deadLetterQueue.queueName)}`,
        `AWS/SQS ApproximateNumberOfMessagesVisible QueueName={{GetAtt:${scheduleQueue.logicalId}.QueueName}}`,
        `AWS/SQS ApproximateAgeOfOldestMessage QueueName=${fixture.canonical(crawlio.ingestQueue.queueName)}`,
        `AWS/Lambda Errors FunctionName=${fixture.canonical(crawlio.ingestFunction.functionName)}`,
        `Crawlio OldestPublishingReceiptAgeSeconds ObjectsTable=${fixture.canonical(fixture.state.objectsTable.tableName)}`,
        ...executionsOf(crawlio.reconcileTableStateMachine),
        ...executionsOf(crawlio.reconcileAllStateMachine)
    ].sort();
}

describe('Reconcile edge cases', () => {
    describe('Lambda retry policy', () => {
        it('gives every Lambda task in both state machines exactly the Lambda service-exception retry and the transient retry', () => {
            const fixture = createFixture();
            const tasks = lambdaTasksOf(fixture);

            const retries = tasks.map((task) => task.Retry ?? []);

            expect(tasks).toHaveLength(5);
            expect(retries.map((entries) => entries.length)).toEqual(tasks.map(() => 2));
            expect(retries.map(([serviceExceptions]) => ({ ...serviceExceptions, ErrorEquals: [...serviceExceptions.ErrorEquals].sort() }))).toEqual(
                tasks.map(() => ({ ErrorEquals: SERVICE_EXCEPTION_ERRORS, ...SERVICE_EXCEPTION_RETRY_SETTINGS }))
            );
            expect(retries.map(([, transient]) => [...transient.ErrorEquals].sort())).toEqual(tasks.map(() => TRANSIENT_ERRORS));
        });
    });

    describe('tuning', () => {
        it.each(TUNABLES)('rejects an unresolved number for $name and names the prop', ({ name, setTo }) => {
            const message = messageThrownBy(() => createFixture(setTo(UNRESOLVED_NUMBER)));

            expect(message).toContain(name);
        });

        it('names only the invalid tunable when the other two are valid', () => {
            const message = messageThrownBy(() =>
                createFixture({ reconcileItemConcurrency: 0, reconcileTableConcurrency: 7, reconcileToleratedFailurePercentage: 12.5 })
            );

            expect(message).toContain('reconcileItemConcurrency');
            expect(message).not.toContain('reconcileTableConcurrency');
            expect(message).not.toContain('reconcileToleratedFailurePercentage');
        });

        it('applies the defaults when the tunables are passed as undefined', () => {
            const fixture = createFixture({
                reconcileItemConcurrency: undefined,
                reconcileTableConcurrency: undefined,
                reconcileToleratedFailurePercentage: undefined
            });

            const { applyPlanItems } = new ReconcileTableFlow(fixture);
            const { tableMap } = new ReconcileAllFlow(fixture);

            expect(applyPlanItems.MaxConcurrency).toBe(5);
            expect(tableMap.MaxConcurrency).toBe(2);
            expect(applyPlanItems.ToleratedFailurePercentage ?? 0).toBe(0);
        });
    });

    describe('result writer', () => {
        it.each(FOLDER_NAMED_ARCHIVE_PREFIXES)('writes the results of the archive prefix %s to a reconcile/results/ folder directly below it', (archivePrefix) => {
            const { applyPlanItems, fixture } = flowWithArchivePrefix(archivePrefix);

            expect(applyPlanItems.ResultWriter?.Parameters?.Prefix).toBe(`${archivePrefix}${RESULTS_FOLDER}`);
            expect(writableResourcesOf(fixture)).toEqual([resultsObjectsArnOf(fixture, archivePrefix)]);
        });

        it('writes the results into the archive bucket that CrawlioState created and puts only under the results prefix', () => {
            const fixture = createFixtureWithState((stack) => new CrawlioState(stack, 'State'));

            const { applyPlanItems } = new ReconcileTableFlow(fixture);

            expect(applyPlanItems.ResultWriter?.Parameters).toEqual({
                Bucket: fixture.canonical(fixture.archiveBucket.bucketName),
                Prefix: `${ARCHIVE_PREFIX}${RESULTS_FOLDER}`
            });
            expect(writableResourcesOf(fixture)).toEqual([resultsObjectsArnOf(fixture, ARCHIVE_PREFIX)]);
        });

        it('keeps the results prefix and its single grant with the ResultWriterV2 feature flag on', () => {
            const context = { [STEPFUNCTIONS_USE_DISTRIBUTED_MAP_RESULT_WRITER_V2]: true };
            const app = new App({ context });
            const fixture = createFixture({}, app);

            const { applyPlanItems } = new ReconcileTableFlow(fixture);

            expect(applyPlanItems.ResultWriter?.Parameters).toEqual({ Bucket: ARCHIVE_BUCKET_NAME, Prefix: `${ARCHIVE_PREFIX}${RESULTS_FOLDER}` });
            expect(writableResourcesOf(fixture)).toEqual([resultsObjectsArnOf(fixture, ARCHIVE_PREFIX)]);
        });

        it('grants every result-writing action on the results prefix only', () => {
            const fixture = createFixture();
            const allowed = reconcileTableStatements(fixture).allowed;

            const resourcesByAction = RESULT_WRITING_ACTIONS.map((action) => allowed.granting(action).resources);

            expect(resourcesByAction).toEqual(RESULT_WRITING_ACTIONS.map(() => [resultsObjectsArnOf(fixture, ARCHIVE_PREFIX)]));
        });
    });

    describe('alarms', () => {
        it('alarms only on the metric of the runtime catalog, in its namespace and with its dimension', () => {
            const published = publishedPublishingMetric();
            const fixture = createFixture();

            const alarmsInNamespace = fixture.resources
                .ofType('AWS::CloudWatch::Alarm')
                .filter(({ properties }) => properties.Namespace === published.namespace);

            expect(alarmsInNamespace.map(({ properties }) => properties.MetricName)).toEqual([published.name]);
            expect(alarmsInNamespace.map(dimensionNamesOf)).toEqual([[published.dimension]]);
        });
    });

    describe('with two crawlios in one stack', () => {
        function createTwinCrawlios(): { fixture: CrawlioFixture; first: Crawlio; second: Crawlio } {
            const fixture = createFixture({ reconcileItemConcurrency: 7, reconcileTableConcurrency: 3, reconcileToleratedFailurePercentage: 10 });
            const second = fixture.addCrawlio('Second', { reconcileItemConcurrency: 9 });

            return { fixture, first: fixture.crawlio, second };
        }

        it('tunes the reconcile fan-out of each crawlio on its own', () => {
            const { fixture, first, second } = createTwinCrawlios();

            const tuning = [first, second].map((crawlio) => [
                applyPlanItemsOf(fixture, crawlio).MaxConcurrency,
                applyPlanItemsOf(fixture, crawlio).ToleratedFailurePercentage ?? 0,
                tableMapOf(fixture, crawlio).MaxConcurrency
            ]);

            expect(tuning).toEqual([
                [7, 10, 3],
                [9, 0, 2]
            ]);
        });

        it('dead-letters each schedule to a queue of its own that only its own rule may send to', () => {
            const { fixture, first, second } = createTwinCrawlios();
            const rules = [first, second].map((crawlio) => scheduleRuleOf(fixture, crawlio));

            const queues = rules.map((rule) => scheduleDeadLetterQueueOf(fixture, rule));
            const senderRules = queues.map((queue) =>
                fixture.resources
                    .queuePolicyStatements(queue)
                    .allowed.where((statement) => statement.principalServices.includes(EVENT_BRIDGE_SERVICE))
                    .all.flatMap((statement) => statement.conditionValuesUnderAnyOperator('aws:SourceArn'))
            );

            expect(new Set(queues.map((queue) => queue.logicalId)).size).toBe(2);
            expect(senderRules).toEqual(rules.map((rule) => [canonicalForm(fixture.resources.arnOf(rule))]));
        });

        it('watches only the queues, the function, the state machines and the objects table of the crawlio that owns each alarm', () => {
            const { fixture, first, second } = createTwinCrawlios();

            const watched = [first, second].map((crawlio) => alarmsOf(fixture, crawlio).map(watchedBy).sort());

            expect(watched).toEqual([first, second].map((crawlio) => expectedWatchesOf(fixture, crawlio)));
        });
    });
});
