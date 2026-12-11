import { Duration, FeatureFlags } from 'aws-cdk-lib';
import { Rule, RuleTargetInput, Schedule } from 'aws-cdk-lib/aws-events';
import { SfnStateMachine } from 'aws-cdk-lib/aws-events-targets';
import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { Queue } from 'aws-cdk-lib/aws-sqs';
import {
    Choice,
    Condition,
    DefinitionBody,
    DistributedMap,
    DistributedMapProps,
    Errors,
    Fail,
    IChainable,
    IntegrationPattern,
    JsonPath,
    Map as MapState,
    Pass,
    S3JsonItemReader,
    StateMachine,
    StateMachineType,
    Succeed,
    TaskInput
} from 'aws-cdk-lib/aws-stepfunctions';
import { StepFunctionsStartExecution } from 'aws-cdk-lib/aws-stepfunctions-tasks';
import { STEPFUNCTIONS_USE_DISTRIBUTED_MAP_RESULT_WRITER_V2 } from 'aws-cdk-lib/cx-api';
import { Construct } from 'constructs';
import { ArchiveLocation } from './ArchiveLocation';
import { CrawlioDeadLetterQueue } from './CrawlioDeadLetterQueue';
import { CrawlioFunctions } from './CrawlioFunctions';
import { RECONCILE_ALL_TIMEOUT, RECONCILE_TABLE_TIMEOUT } from './CrawlioTimeouts';
import { ReconcileResultWriter, ReconcileResultWriterV2 } from './ReconcileResultWriters';
import { RetriedLambdaInvoke } from './RetriedLambdaInvoke';

const FUNCTION_PAYLOAD = '$.Payload';
const PLAN_FILE_BUCKET = JsonPath.stringAt('$.bucket');
const PLAN_FILE_KEY = JsonPath.stringAt('$.key');
const APPLIED_PLAN_ITEMS = '$.applied';
const CAUGHT_ERROR = '$.error';
const FAILED_PLAN_ITEM_COUNT = '$.failed';
const EXECUTION_INPUT = '$$.Execution.Input';
const EXECUTION_ID = '$$.Execution.Id';
const EXECUTION_START_TIME = '$$.Execution.StartTime';
const LISTED_TABLES = '$.tables';
const SCHEDULED_RECONCILE_INPUT = { apply: true, scope: 'recent' };
const SCHEDULE_RETRY_ATTEMPTS = 3;
const SCHEDULE_MAXIMUM_EVENT_AGE = Duration.hours(1);

export interface ReconcileWorkflowProps {
    readonly functions: CrawlioFunctions;
    readonly archive: ArchiveLocation;
    readonly itemConcurrency: number;
    readonly tableConcurrency: number;
    readonly toleratedFailurePercentage: number;
    readonly schedule: Schedule;
}

export class ReconcileWorkflow extends Construct {
    readonly reconcileTable: StateMachine;
    readonly reconcileAll: StateMachine;
    readonly scheduleDeadLetterQueue: Queue;

    constructor(scope: Construct, id: string, private readonly props: ReconcileWorkflowProps) {
        super(scope, id);

        this.reconcileTable = this.createReconcileTable();
        this.reconcileAll = this.createReconcileAll();
        this.scheduleDeadLetterQueue = this.scheduleReconcileAll();
    }

    private createReconcileTable(): StateMachine {
        const reconcileTable = new StateMachine(this, 'ReconcileTable', {
            definitionBody: DefinitionBody.fromChainable(this.planApplyAndSummarize()),
            stateMachineType: StateMachineType.STANDARD,
            timeout: RECONCILE_TABLE_TIMEOUT
        });
        reconcileTable.addToRolePolicy(this.allowReadingPlanFiles());

        return reconcileTable;
    }

    private planApplyAndSummarize(): IChainable {
        const planTable = new RetriedLambdaInvoke(this, 'PlanTable', {
            lambdaFunction: this.props.functions.planTable,
            outputPath: FUNCTION_PAYLOAD
        });
        const applyPlanItems = this.applyEachPlanItem();
        const summarizeRun = this.summarize('SummarizeRun', APPLIED_PLAN_ITEMS, { outputPath: FUNCTION_PAYLOAD });
        applyPlanItems.addCatch(this.summarizeThenFail(), { errors: [Errors.ALL], resultPath: CAUGHT_ERROR });

        return planTable.next(applyPlanItems).next(summarizeRun).next(this.succeedUnlessPlanItemsFailed());
    }

    private applyEachPlanItem(): DistributedMap {
        const applyPartition = new RetriedLambdaInvoke(this, 'ApplyPartition', {
            lambdaFunction: this.props.functions.applyPartition
        });

        return new DistributedMap(this, 'ApplyPlanItems', {
            itemReader: new S3JsonItemReader({ bucketNamePath: PLAN_FILE_BUCKET, key: PLAN_FILE_KEY }),
            maxConcurrency: this.props.itemConcurrency,
            toleratedFailurePercentage: this.props.toleratedFailurePercentage,
            resultPath: APPLIED_PLAN_ITEMS,
            ...this.resultWriter()
        }).itemProcessor(applyPartition);
    }

    private resultWriter(): Pick<DistributedMapProps, 'resultWriter' | 'resultWriterV2'> {
        const { archive } = this.props;

        return FeatureFlags.of(this).isEnabled(STEPFUNCTIONS_USE_DISTRIBUTED_MAP_RESULT_WRITER_V2)
            ? { resultWriterV2: new ReconcileResultWriterV2(archive) }
            : { resultWriter: new ReconcileResultWriter(archive) };
    }

    private summarizeThenFail(): IChainable {
        const summarizeFailedRun = this.summarize('SummarizeFailedRun', CAUGHT_ERROR, { resultPath: JsonPath.DISCARD });
        const runFailed = new Fail(this, 'ApplyPlanItemsFailed', {
            error: 'ApplyPlanItemsFailed',
            cause: 'The plan items could not be applied to completion'
        });

        return summarizeFailedRun.next(runFailed);
    }

    private summarize(id: string, resultPath: string, props: { outputPath?: string; resultPath?: string }): RetriedLambdaInvoke {
        return new RetriedLambdaInvoke(this, id, {
            lambdaFunction: this.props.functions.summarizeRun,
            payload: TaskInput.fromObject({
                database: JsonPath.stringAt(`${EXECUTION_INPUT}.database`),
                table: JsonPath.stringAt(`${EXECUTION_INPUT}.table`),
                apply: JsonPath.objectAt(`${EXECUTION_INPUT}.apply`),
                scope: JsonPath.stringAt(`${EXECUTION_INPUT}.scope`),
                executionArn: JsonPath.stringAt(EXECUTION_ID),
                startedAt: JsonPath.stringAt(EXECUTION_START_TIME),
                result: JsonPath.objectAt(resultPath)
            }),
            ...props
        });
    }

    private succeedUnlessPlanItemsFailed(): Choice {
        const someFailed = new Fail(this, 'PlanItemsFailed', {
            error: 'PlanItemsFailed',
            cause: 'At least one plan item failed'
        });

        return new Choice(this, 'AnyPlanItemFailed')
            .when(Condition.numberGreaterThan(FAILED_PLAN_ITEM_COUNT, 0), someFailed)
            .otherwise(new Succeed(this, 'ReconcileSucceeded'));
    }

    private allowReadingPlanFiles(): PolicyStatement {
        return new PolicyStatement({
            actions: ['s3:GetObject'],
            resources: [this.props.archive.reconcilePlanObjectsArn]
        });
    }

    private createReconcileAll(): StateMachine {
        return new StateMachine(this, 'ReconcileAll', {
            definitionBody: DefinitionBody.fromChainable(this.listThenReconcileEachTable()),
            stateMachineType: StateMachineType.STANDARD,
            timeout: RECONCILE_ALL_TIMEOUT
        });
    }

    private listThenReconcileEachTable(): IChainable {
        const listTables = new RetriedLambdaInvoke(this, 'ListTables', {
            lambdaFunction: this.props.functions.listTables,
            outputPath: FUNCTION_PAYLOAD
        });

        return listTables.next(this.reconcileEachListedTable());
    }

    private reconcileEachListedTable(): MapState {
        const startReconcileTable = new StepFunctionsStartExecution(this, 'StartReconcileTable', {
            stateMachine: this.reconcileTable,
            integrationPattern: IntegrationPattern.RUN_JOB
        });
        startReconcileTable.addCatch(new Pass(this, 'ReconcileTableFailed'), { errors: [Errors.ALL], resultPath: CAUGHT_ERROR });

        return new MapState(this, 'ReconcileEachTable', {
            itemsPath: LISTED_TABLES,
            maxConcurrency: this.props.tableConcurrency,
            resultPath: JsonPath.DISCARD
        }).itemProcessor(startReconcileTable);
    }

    private scheduleReconcileAll(): Queue {
        const deadLetterQueue = new CrawlioDeadLetterQueue(this, 'ScheduleDeadLetterQueue');
        new Rule(this, 'ReconcileSchedule', {
            schedule: this.props.schedule,
            targets: [
                new SfnStateMachine(this.reconcileAll, {
                    input: RuleTargetInput.fromObject(SCHEDULED_RECONCILE_INPUT),
                    deadLetterQueue,
                    retryAttempts: SCHEDULE_RETRY_ATTEMPTS,
                    maxEventAge: SCHEDULE_MAXIMUM_EVENT_AGE
                })
            ]
        });

        return deadLetterQueue;
    }
}
