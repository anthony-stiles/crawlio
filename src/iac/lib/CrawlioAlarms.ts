import { Duration } from 'aws-cdk-lib';
import { Alarm, ComparisonOperator, IMetric, Metric, MetricOptions, Stats, TreatMissingData } from 'aws-cdk-lib/aws-cloudwatch';
import { SnsAction } from 'aws-cdk-lib/aws-cloudwatch-actions';
import { ITable } from 'aws-cdk-lib/aws-dynamodb';
import { IFunction } from 'aws-cdk-lib/aws-lambda';
import { ITopic } from 'aws-cdk-lib/aws-sns';
import { IQueue } from 'aws-cdk-lib/aws-sqs';
import { IStateMachine } from 'aws-cdk-lib/aws-stepfunctions';
import { Construct } from 'constructs';

const ALARM_PERIOD = Duration.minutes(5);
const ALARM_EVALUATION_PERIODS = 1;
const ANY_OCCURRENCE_THRESHOLD = 0;
const OLDEST_MESSAGE_AGE_THRESHOLD = Duration.minutes(15).toSeconds();
const OLDEST_PUBLISHING_RECEIPT_AGE_THRESHOLD = Duration.hours(1).toSeconds();
const CRAWLIO_METRIC_NAMESPACE = 'Crawlio';
const OLDEST_PUBLISHING_RECEIPT_AGE_METRIC = 'OldestPublishingReceiptAgeSeconds';
const MAXIMUM_PER_PERIOD: MetricOptions = { statistic: Stats.MAXIMUM, period: ALARM_PERIOD };
const SUM_PER_PERIOD: MetricOptions = { statistic: Stats.SUM, period: ALARM_PERIOD };

export interface CrawlioAlarmsProps {
    readonly deadLetterQueue: IQueue;
    readonly scheduleDeadLetterQueue: IQueue;
    readonly ingestQueue: IQueue;
    readonly ingestFunction: IFunction;
    readonly objectsTable: ITable;
    readonly reconcileTable: IStateMachine;
    readonly reconcileAll: IStateMachine;
    readonly alarmTopic?: ITopic;
}

export class CrawlioAlarms extends Construct {
    constructor(scope: Construct, id: string, private readonly props: CrawlioAlarmsProps) {
        super(scope, id);

        this.alarmOnDeadLetters();
        this.alarmOnScheduleDeadLetters();
        this.alarmOnIngestErrors();
        this.alarmOnStaleIngestMessages();
        this.alarmOnStalePublishingReceipts();
        this.alarmOnUnsuccessfulExecutions('ReconcileTable', this.props.reconcileTable);
        this.alarmOnUnsuccessfulExecutions('ReconcileAll', this.props.reconcileAll);
    }

    private alarmOnDeadLetters(): void {
        const visibleDeadLetters = this.props.deadLetterQueue.metricApproximateNumberOfMessagesVisible(MAXIMUM_PER_PERIOD);

        this.alarmAbove('DeadLetterQueueNotEmpty', visibleDeadLetters, ANY_OCCURRENCE_THRESHOLD);
    }

    private alarmOnScheduleDeadLetters(): void {
        const visibleDeadLetters = this.props.scheduleDeadLetterQueue.metricApproximateNumberOfMessagesVisible(MAXIMUM_PER_PERIOD);

        this.alarmAbove('ScheduleDeadLetterQueueNotEmpty', visibleDeadLetters, ANY_OCCURRENCE_THRESHOLD);
    }

    private alarmOnIngestErrors(): void {
        const ingestErrors = this.props.ingestFunction.metricErrors(SUM_PER_PERIOD);

        this.alarmAbove('IngestFunctionErrors', ingestErrors, ANY_OCCURRENCE_THRESHOLD);
    }

    private alarmOnStaleIngestMessages(): void {
        const oldestMessageAge = this.props.ingestQueue.metricApproximateAgeOfOldestMessage(MAXIMUM_PER_PERIOD);

        this.alarmAbove('IngestQueueOldestMessageAge', oldestMessageAge, OLDEST_MESSAGE_AGE_THRESHOLD);
    }

    private alarmOnStalePublishingReceipts(): void {
        const oldestReceiptAge = new Metric({
            namespace: CRAWLIO_METRIC_NAMESPACE,
            metricName: OLDEST_PUBLISHING_RECEIPT_AGE_METRIC,
            dimensionsMap: { ObjectsTable: this.props.objectsTable.tableName },
            ...MAXIMUM_PER_PERIOD
        });

        this.alarmAbove('PublishingReceiptOldestAge', oldestReceiptAge, OLDEST_PUBLISHING_RECEIPT_AGE_THRESHOLD);
    }

    private alarmOnUnsuccessfulExecutions(name: string, stateMachine: IStateMachine): void {
        const failed = stateMachine.metricFailed(SUM_PER_PERIOD);
        const timedOut = stateMachine.metricTimedOut(SUM_PER_PERIOD);
        const aborted = stateMachine.metricAborted(SUM_PER_PERIOD);

        this.alarmAbove(`${name}Failed`, failed, ANY_OCCURRENCE_THRESHOLD);
        this.alarmAbove(`${name}TimedOut`, timedOut, ANY_OCCURRENCE_THRESHOLD);
        this.alarmAbove(`${name}Aborted`, aborted, ANY_OCCURRENCE_THRESHOLD);
    }

    private alarmAbove(id: string, metric: IMetric, threshold: number): void {
        const alarm = new Alarm(this, id, {
            metric,
            threshold,
            evaluationPeriods: ALARM_EVALUATION_PERIODS,
            comparisonOperator: ComparisonOperator.GREATER_THAN_THRESHOLD,
            treatMissingData: TreatMissingData.NOT_BREACHING
        });

        if (this.props.alarmTopic) {
            alarm.addAlarmAction(new SnsAction(this.props.alarmTopic));
        }
    }
}
