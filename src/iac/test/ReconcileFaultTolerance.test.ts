import { Stack } from 'aws-cdk-lib';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { IStateMachine } from 'aws-cdk-lib/aws-stepfunctions';
import { readFileSync } from 'fs';
import { join } from 'path';
import { CrawlioState } from '../lib';
import { ARCHIVE_PREFIX } from './support/CrawlioContract';
import { ARCHIVE_BUCKET_NAME, CrawlioFixture, createFixture, createFixtureWithState } from './support/CrawlioFixture';
import { APPLY_PARTITION_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, SUMMARIZE_RUN_HANDLER } from './support/CrawlioFunctions';
import { DocumentDrift } from './support/DocumentDrift';
import { PolicyStatements } from './support/PolicyStatements';
import { ReconcileTableFlow, reconcileAllFlow, reconcileTableFlow } from './support/ReconcileFlows';
import { AslState, catchOf, invokedFunctionIdOf, isLambdaInvocation, processorStateNamed } from './support/StateMachineDefinition';
import { asObject, asText, canonicalForm } from './support/TemplateJson';

const TRANSIENT_ERRORS = ['Lambda.TooManyRequestsException', 'TransientError'];
const TRANSIENT_RETRY_SETTINGS = { IntervalSeconds: 2, BackoffRate: 2, MaxAttempts: 6, MaxDelaySeconds: 30, JitterStrategy: 'FULL' };
const CATCH_ALL = 'States.ALL';
const PUT_OBJECT_RESOURCE = /:states:::s3:putObject$/;
const RESULTS_FOLDER = 'reconcile/results';
const CUSTOM_ARCHIVE_PREFIX = 'lake-archive/crawlio/';
const SUMMARY_PAYLOAD_KEYS = ['apply.$', 'database.$', 'executionArn.$', 'result.$', 'scope.$', 'startedAt.$', 'table.$'];
const RUN_IDENTITY_KEYS = ['apply.$', 'database.$', 'scope.$', 'table.$'];
const INTERFACES_FILE = join(__dirname, '..', '..', '..', 'documentation', 'architecture', 'interfaces.md');
const SUMMARIZE_CONTRACT_ROW = /^\| reconcile-summarize \|.*$/m;
const DOCUMENTED_SUMMARIZE_INPUT = /input `\{([^}]*)\}`/;
const QUOTED_NAME = /"(\w+)"/g;
const OWN_EXECUTION_ARN = /^arn:\{\{Ref:AWS::Partition\}\}:states:\{\{Ref:AWS::Region\}\}:\{\{Ref:AWS::AccountId\}\}:execution:/;

interface StateMachineUnderTest {
    readonly name: string;
    readonly find: (fixture: CrawlioFixture) => IStateMachine;
    readonly lambdaInvocations: number;
}

interface InvocationUnderTest {
    readonly machine: string;
    readonly find: (fixture: CrawlioFixture) => IStateMachine;
    readonly handler: string;
    readonly count: number;
}

interface SummaryInvocation {
    readonly name: string;
    readonly summarize: (flow: ReconcileTableFlow) => AslState;
    readonly resultPath: (flow: ReconcileTableFlow) => string | null | undefined;
}

interface ArchiveLayout {
    readonly name: string;
    readonly create: () => ReconcileTableFlow;
    readonly prefix: string;
}

const findReconcileTable = (fixture: CrawlioFixture): IStateMachine => fixture.crawlio.reconcileTableStateMachine;
const findReconcileAll = (fixture: CrawlioFixture): IStateMachine => fixture.crawlio.reconcileAllStateMachine;

const STATE_MACHINES: readonly StateMachineUnderTest[] = [
    { name: 'ReconcileAll', find: findReconcileAll, lambdaInvocations: 1 },
    { name: 'ReconcileTable', find: findReconcileTable, lambdaInvocations: 4 }
];

const LAMBDA_INVOCATIONS: readonly InvocationUnderTest[] = [
    { machine: 'ReconcileAll', find: findReconcileAll, handler: LIST_TABLES_HANDLER, count: 1 },
    { machine: 'ReconcileTable', find: findReconcileTable, handler: PLAN_TABLE_HANDLER, count: 1 },
    { machine: 'ReconcileTable', find: findReconcileTable, handler: APPLY_PARTITION_HANDLER, count: 1 },
    { machine: 'ReconcileTable', find: findReconcileTable, handler: SUMMARIZE_RUN_HANDLER, count: 2 }
];

const SUMMARY_INVOCATIONS: readonly SummaryInvocation[] = [
    { name: 'SummarizeRun', summarize: (flow) => flow.summarizeRun, resultPath: (flow) => flow.applyPlanItems.ResultPath },
    {
        name: 'SummarizeFailedRun',
        summarize: (flow) => flow.summarizeFailedRun,
        resultPath: (flow) => catchOf(flow.applyPlanItems, CATCH_ALL).ResultPath
    }
];

const ARCHIVE_LAYOUTS: readonly ArchiveLayout[] = [
    { name: 'the default archive prefix', create: () => reconcileTableFlow(), prefix: ARCHIVE_PREFIX },
    { name: 'a custom archive prefix', create: () => flowWithArchivePrefix(CUSTOM_ARCHIVE_PREFIX), prefix: CUSTOM_ARCHIVE_PREFIX }
];

function flowWithArchivePrefix(archivePrefix: string): ReconcileTableFlow {
    const fixture = createFixtureWithState(
        (stack: Stack) => new CrawlioState(stack, 'State', { archiveBucket: Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME), archivePrefix })
    );

    return new ReconcileTableFlow(fixture);
}

function transientRetriesOf(state: AslState): readonly object[] {
    return (state.Retry ?? []).filter((retry) => JSON.stringify([...retry.ErrorEquals].sort()) === JSON.stringify(TRANSIENT_ERRORS));
}

function summarizeFunctionIdOf(fixture: CrawlioFixture): string {
    return fixture.resources.functionHandledBy(SUMMARIZE_RUN_HANDLER).logicalId;
}

function reconcileTableStatements(fixture: CrawlioFixture): PolicyStatements {
    const stateMachine = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

    return fixture.resources.statementsOf(fixture.resources.roleOf(stateMachine));
}

function payloadOf(state: AslState): Record<string, unknown> {
    return asObject(state.Parameters?.Payload);
}

function documentedSummarizeInputNames(): string[] {
    const [row = ''] = SUMMARIZE_CONTRACT_ROW.exec(readFileSync(INTERFACES_FILE, 'utf8')) ?? [];
    const [, inputList = ''] = DOCUMENTED_SUMMARIZE_INPUT.exec(row) ?? [];

    return [...inputList.matchAll(QUOTED_NAME)].map(([, name]) => name);
}

describe('Reconcile fault tolerance', () => {
    describe('Lambda retry policy', () => {
        it.each(LAMBDA_INVOCATIONS)(
            'retries the $handler invocation in $machine on throttling and TransientError with jittered exponential backoff',
            ({ find, handler, count }) => {
                const fixture = createFixture();
                const functionId = fixture.resources.functionHandledBy(handler).logicalId;

                const invocations = fixture
                    .definitionOf(find(fixture))
                    .allStates.filter(isLambdaInvocation)
                    .filter((state) => invokedFunctionIdOf(state) === functionId);

                expect(invocations).toHaveLength(count);
                for (const invocation of invocations) {
                    expect(transientRetriesOf(invocation)).toEqual([expect.objectContaining(TRANSIENT_RETRY_SETTINGS)]);
                }
            }
        );

        it.each(STATE_MACHINES)('retries every Lambda invocation in $name', ({ find, lambdaInvocations }) => {
            const fixture = createFixture();

            const invocations = fixture.definitionOf(find(fixture)).allStates.filter(isLambdaInvocation);

            expect(invocations).toHaveLength(lambdaInvocations);
            expect(invocations.map((invocation) => transientRetriesOf(invocation).length)).toEqual(invocations.map(() => 1));
        });

        it.each(STATE_MACHINES)('retries on no catch-all error anywhere in $name', ({ find }) => {
            const fixture = createFixture();

            const retriedErrors = fixture.definitionOf(find(fixture)).allStates.flatMap((state) => (state.Retry ?? []).flatMap((retry) => retry.ErrorEquals));

            expect(retriedErrors).not.toContain(CATCH_ALL);
        });
    });

    describe('ReconcileTable', () => {
        it('names the states it is made of', () => {
            const { definition } = reconcileTableFlow();

            expect(definition.stateNames).toEqual(expect.arrayContaining(['PlanTable', 'ApplyPlanItems', 'SummarizeRun', 'SummarizeFailedRun']));
        });

        it('plans the table first and applies the plan items with a distributed map next', () => {
            const flow = reconcileTableFlow();

            expect(invokedFunctionIdOf(flow.planTable)).toBe(flow.fixture.resources.functionHandledBy(PLAN_TABLE_HANDLER).logicalId);
            expect(flow.applyPlanItems.Type).toBe('Map');
            expect(flow.applyPlanItems.ItemProcessor?.ProcessorConfig?.Mode).toBe('DISTRIBUTED');
        });

        describe.each(ARCHIVE_LAYOUTS)('with $name', ({ create, prefix }) => {
            it('writes the map results through a result writer to the archive bucket', () => {
                const { applyPlanItems, fixture } = create();

                expect(applyPlanItems.ResultWriter?.Resource).toMatch(PUT_OBJECT_RESOURCE);
                expect(applyPlanItems.ResultWriter?.Parameters?.Bucket).toBe(fixture.canonical(fixture.archiveBucket.bucketName));
            });

            it(`writes the map results under ${prefix}reconcile/results`, () => {
                const { applyPlanItems } = create();

                const resultsPrefix = asText(applyPlanItems.ResultWriter?.Parameters?.Prefix);

                expect(resultsPrefix.replace(/\/$/, '')).toBe(`${prefix}${RESULTS_FOLDER}`);
            });

            it('lets ReconcileTable put objects only under the results prefix', () => {
                const { fixture } = create();

                const writable = reconcileTableStatements(fixture).allowed.granting('s3:PutObject');

                expect(writable.resources).toEqual([fixture.canonical(fixture.archiveBucket.arnForObjects(`${prefix}${RESULTS_FOLDER}/*`))]);
            });
        });

        it('keeps the map result on a path of its own so the run can be summarized', () => {
            const { applyPlanItems } = reconcileTableFlow();

            expect(applyPlanItems.ResultPath).toEqual(expect.any(String));
        });

        it('catches every ApplyPlanItems failure on a field of its own without losing the input', () => {
            const { applyPlanItems } = reconcileTableFlow();

            const failureCatch = catchOf(applyPlanItems, CATCH_ALL);

            expect(failureCatch.ResultPath).toMatch(/^\$\.[A-Za-z]\w*$/);
        });

        it('summarizes a caught failure with the summarize function and then fails the execution', () => {
            const flow = reconcileTableFlow();

            const failedRun = flow.summarizeFailedRun;

            expect(isLambdaInvocation(failedRun)).toBe(true);
            expect(invokedFunctionIdOf(failedRun)).toBe(summarizeFunctionIdOf(flow.fixture));
            expect(flow.definition.stateAfter(failedRun).Type).toBe('Fail');
        });

        it('summarizes the applied plan items with the same summarize function on success', () => {
            const flow = reconcileTableFlow();

            const run = flow.summarizeRun;

            expect(isLambdaInvocation(run)).toBe(true);
            expect(invokedFunctionIdOf(run)).toBe(summarizeFunctionIdOf(flow.fixture));
        });

        it('hands only the function payload on from the summarize task', () => {
            const { summarizeRun } = reconcileTableFlow();

            expect(summarizeRun.OutputPath).toBe('$.Payload');
        });

        it('chooses the outcome of the run by the number of failed plan items', () => {
            const { outcomeChoice } = reconcileTableFlow();

            expect(outcomeChoice.Type).toBe('Choice');
            expect(outcomeChoice.Choices).toEqual([expect.objectContaining({ Variable: '$.failed', NumericGreaterThan: 0 })]);
        });

        it('fails the execution when any plan item failed', () => {
            const { failedOutcome } = reconcileTableFlow();

            expect(failedOutcome.Type).toBe('Fail');
        });

        it('succeeds the execution otherwise', () => {
            const { successfulOutcome } = reconcileTableFlow();

            expect(successfulOutcome.Type).toBe('Succeed');
        });

        describe.each(SUMMARY_INVOCATIONS)('the $name payload', ({ summarize, resultPath }) => {
            it('carries exactly the run identity, the execution ARN, the start time and the result', () => {
                const flow = reconcileTableFlow();

                const payload = payloadOf(summarize(flow));

                expect(Object.keys(payload).sort()).toEqual(SUMMARY_PAYLOAD_KEYS);
            });

            it('is documented in interfaces.md with exactly the input names it passes', () => {
                const flow = reconcileTableFlow();

                const payload = payloadOf(summarize(flow));

                const drift = DocumentDrift.between(
                    'reconcile-summarize input',
                    documentedSummarizeInputNames(),
                    Object.keys(payload).map((key) => key.replace(/\.\$$/, ''))
                );
                expect(DocumentDrift.describeAll([drift])).toEqual([]);
            });

            it('reads the execution ARN from the execution context', () => {
                const flow = reconcileTableFlow();

                const payload = payloadOf(summarize(flow));

                expect(payload['executionArn.$']).toBe('$$.Execution.Id');
            });

            it('reads the start time of the run from the execution context', () => {
                const flow = reconcileTableFlow();

                const payload = payloadOf(summarize(flow));

                expect(payload['startedAt.$']).toBe('$$.Execution.StartTime');
            });

            it('reads the result from where the map output or the caught error was stored', () => {
                const flow = reconcileTableFlow();

                const payload = payloadOf(summarize(flow));

                expect(payload['result.$']).toBe(resultPath(flow));
            });

            it.each(RUN_IDENTITY_KEYS)('reads %s from the state', (key) => {
                const flow = reconcileTableFlow();

                const payload = payloadOf(summarize(flow));

                expect(payload[key]).toEqual(expect.stringMatching(/^\$/));
            });
        });

        describe('permissions', () => {
            it('keeps PutObject on ReconcileTable away from the archive as a whole', () => {
                const { fixture } = reconcileTableFlow();

                const writable = reconcileTableStatements(fixture).allowed.granting('s3:PutObject');

                expect(writable.resources).not.toContain(fixture.canonical(fixture.archiveBucket.arnForObjects('*')));
                expect(writable.resources).not.toContain(fixture.canonical(fixture.archiveBucket.arnForObjects(`${ARCHIVE_PREFIX}*`)));
                expect(writable.resources).not.toContain('*');
            });

            it('allows ReconcileTable no S3 deletion and no wildcard S3 action', () => {
                const { fixture } = reconcileTableFlow();

                const s3Actions = reconcileTableStatements(fixture).allowed.servicing('s3').actions;

                expect(s3Actions.filter((action) => action.includes('*') || /Delete/.test(action))).toEqual([]);
            });

            it('lets ReconcileTable invoke the summarize function', () => {
                const { fixture } = reconcileTableFlow();
                const summarize = fixture.resources.functionHandledBy(SUMMARIZE_RUN_HANDLER);

                const invocable = reconcileTableStatements(fixture).allowed.granting('lambda:InvokeFunction');

                expect(invocable.resources).toContain(canonicalForm(fixture.resources.arnOf(summarize)));
            });

            it('lets ReconcileTable redrive only the executions of its own state machine', () => {
                const { fixture } = reconcileTableFlow();
                const stateMachine = fixture.resourceFor(fixture.crawlio.reconcileTableStateMachine.stateMachineArn);

                const redrivable = reconcileTableStatements(fixture).allowed.granting('states:RedriveExecution');

                expect(redrivable.size).toBeGreaterThan(0);
                expect(redrivable.resources.filter((resource) => !OWN_EXECUTION_ARN.test(resource) || !resource.includes(stateMachine.logicalId))).toEqual([]);
            });
        });
    });

    describe('ReconcileAll', () => {
        it('lists the tables first', () => {
            const flow = reconcileAllFlow();

            expect(invokedFunctionIdOf(flow.listTables)).toBe(flow.fixture.resources.functionHandledBy(LIST_TABLES_HANDLER).logicalId);
        });

        it('catches every failure of a table reconcile within the item that started it', () => {
            const flow = reconcileAllFlow();

            const failureCatch = catchOf(flow.startReconcileTable, CATCH_ALL);

            expect(processorStateNamed(flow.tableMap, failureCatch.Next).Type).toBe('Pass');
        });

        it('keeps the failure details by storing them on a path', () => {
            const flow = reconcileAllFlow();

            const failureCatch = catchOf(flow.startReconcileTable, CATCH_ALL);

            expect(failureCatch.ResultPath).toEqual(expect.stringMatching(/^\$/));
        });

        it('fails no iteration of the table map', () => {
            const flow = reconcileAllFlow();

            const processedStates = Object.values(flow.tableMap.ItemProcessor?.States ?? {});

            expect(processedStates.filter((state) => state.Type === 'Fail')).toEqual([]);
        });
    });
});
