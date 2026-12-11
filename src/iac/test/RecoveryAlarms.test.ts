import { Duration } from 'aws-cdk-lib';
import { Match } from 'aws-cdk-lib/assertions';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { createFixture, CrawlioFixture } from './support/CrawlioFixture';
import { scheduleDeadLetterQueueOf } from './support/ScheduleRule';
import { canonicalForm, JsonValue, listOf } from './support/TemplateJson';
import { TemplateResource } from './support/TemplateResource';

const ALARM_TYPE = 'AWS::CloudWatch::Alarm';
const ALARM_BEHAVIOUR = { ComparisonOperator: 'GreaterThanThreshold', TreatMissingData: 'notBreaching' };
const PUBLISHING_AGE_METRIC = 'OldestPublishingReceiptAgeSeconds';
const ONE_HOUR = Duration.hours(1).toSeconds();
const FIVE_MINUTES = Duration.minutes(5).toSeconds();

function alarmsOnMetric(fixture: CrawlioFixture, namespace: string, metricName: string): TemplateResource[] {
    return fixture.resources
        .ofType(ALARM_TYPE)
        .filter(({ properties }) => properties.Namespace === namespace && properties.MetricName === metricName);
}

function alarmOnQueue(fixture: CrawlioFixture, queue: TemplateResource): TemplateResource {
    const queueDimensions: JsonValue = [{ Name: 'QueueName', Value: { 'Fn::GetAtt': [queue.logicalId, 'QueueName']}}];
    const matching = alarmsOnMetric(fixture, 'AWS/SQS', 'ApproximateNumberOfMessagesVisible').filter(
        ({ properties }) => JSON.stringify(properties.Dimensions) === JSON.stringify(queueDimensions)
    );
    if (matching.length !== 1) {
        throw new Error(`Expected exactly one visible-messages alarm on ${queue.logicalId} but found ${matching.length}`);
    }

    return matching[0];
}

function publishingAgeAlarmOf(fixture: CrawlioFixture): TemplateResource {
    const [alarm] = alarmsOnMetric(fixture, 'Crawlio', PUBLISHING_AGE_METRIC);

    return alarm;
}

describe('Crawlio recovery alarms', () => {
    describe('on the schedule dead-letter queue', () => {
        it('alarms when it holds a visible message', () => {
            const fixture = createFixture();
            const queue = scheduleDeadLetterQueueOf(fixture);

            fixture.template.hasResourceProperties(ALARM_TYPE, {
                ...ALARM_BEHAVIOUR,
                Namespace: 'AWS/SQS',
                MetricName: 'ApproximateNumberOfMessagesVisible',
                Threshold: 0,
                Dimensions: [{ Name: 'QueueName', Value: { 'Fn::GetAtt': [queue.logicalId, 'QueueName']}}]
            });
        });

        it('is watched by an alarm of its own next to the alarm of the ingest dead-letter queue', () => {
            const fixture = createFixture();

            const scheduleAlarm = alarmOnQueue(fixture, scheduleDeadLetterQueueOf(fixture));
            const ingestAlarm = alarmOnQueue(fixture, fixture.resources.deadLetterQueue());

            expect(scheduleAlarm.logicalId).not.toBe(ingestAlarm.logicalId);
        });

        it('notifies the alarm topic', () => {
            const fixture = createFixture((stack) => ({ alarmTopic: new Topic(stack, 'AlarmTopic') }));
            const alarm = alarmOnQueue(fixture, scheduleDeadLetterQueueOf(fixture));

            const notified = listOf(alarm.properties.AlarmActions).map(canonicalForm);

            expect(notified).toEqual([canonicalForm({ Ref: fixture.resources.only('AWS::SNS::Topic').logicalId })]);
        });
    });

    describe('on publishing receipts', () => {
        it('alarms when the oldest publishing receipt is older than one hour', () => {
            const fixture = createFixture();

            fixture.template.hasResourceProperties(ALARM_TYPE, {
                ...ALARM_BEHAVIOUR,
                Namespace: 'Crawlio',
                MetricName: PUBLISHING_AGE_METRIC,
                Statistic: 'Maximum',
                Period: FIVE_MINUTES,
                Threshold: ONE_HOUR
            });
        });

        it('watches the objects table of the state', () => {
            const fixture = createFixture();

            const { Dimensions } = publishingAgeAlarmOf(fixture).properties;

            expect(Dimensions).toEqual([{ Name: 'ObjectsTable', Value: fixture.reference(fixture.state.objectsTable.tableName) }]);
        });

        it('exists exactly once for a crawlio', () => {
            const fixture = createFixture();

            expect(alarmsOnMetric(fixture, 'Crawlio', PUBLISHING_AGE_METRIC)).toHaveLength(1);
        });

        it('notifies the alarm topic', () => {
            const fixture = createFixture((stack) => ({ alarmTopic: new Topic(stack, 'AlarmTopic') }));

            const notified = listOf(publishingAgeAlarmOf(fixture).properties.AlarmActions).map(canonicalForm);

            expect(notified).toEqual([canonicalForm({ Ref: fixture.resources.only('AWS::SNS::Topic').logicalId })]);
        });
    });

    describe('as a whole', () => {
        it('has eleven alarms, two more than before', () => {
            const fixture = createFixture();

            fixture.template.resourceCountIs(ALARM_TYPE, 11);
        });

        it('keeps the alarms on the ingest queue and the ingest function', () => {
            const fixture = createFixture();

            expect(alarmsOnMetric(fixture, 'AWS/SQS', 'ApproximateAgeOfOldestMessage')).toHaveLength(1);
            expect(alarmsOnMetric(fixture, 'AWS/Lambda', 'Errors')).toHaveLength(1);
            expect(alarmOnQueue(fixture, fixture.resources.deadLetterQueue())).toBeDefined();
        });

        it('keeps the three alarms on each of the two state machines', () => {
            const fixture = createFixture();

            const stateMachineAlarms = fixture.resources.ofType(ALARM_TYPE).filter(({ properties }) => properties.Namespace === 'AWS/States');

            expect(stateMachineAlarms).toHaveLength(6);
        });

        it('notifies the alarm topic from every alarm', () => {
            const fixture = createFixture((stack) => ({ alarmTopic: new Topic(stack, 'AlarmTopic') }));

            fixture.template.allResourcesProperties(ALARM_TYPE, {
                AlarmActions: [{ Ref: fixture.resources.only('AWS::SNS::Topic').logicalId }]
            });
        });

        it('notifies nobody without an alarm topic', () => {
            const fixture = createFixture();

            fixture.template.allResourcesProperties(ALARM_TYPE, { AlarmActions: Match.absent() });
        });
    });
});
