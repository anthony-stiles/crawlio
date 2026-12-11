import { Crawlio } from '../lib';
import { CfnAlarm } from 'aws-cdk-lib/aws-cloudwatch';
import { Match } from 'aws-cdk-lib/assertions';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { CrawlioFixture, createFixture } from './support/CrawlioFixture';
import { TemplateResource } from './support/TemplateResource';
import { canonicalForm, listOf } from './support/TemplateJson';

const ALARM_TYPE = 'AWS::CloudWatch::Alarm';
const IMPORTED_TOPIC_ARN = 'arn:aws:sns:us-east-1:123456789012:imported-alarms';
const ANY_BREACH = 'GreaterThanThreshold';
const PUBLISHING_AGE_METRIC = 'OldestPublishingReceiptAgeSeconds';
const ALARMS_PER_CRAWLIO = 11;
const EXPECTED_ALARMS = [
    ...[1, 2].map(() => `AWS/SQS ApproximateNumberOfMessagesVisible Maximum 300 1 ${ANY_BREACH} 0 notBreaching`),
    `AWS/Lambda Errors Sum 300 1 ${ANY_BREACH} 0 notBreaching`,
    `AWS/SQS ApproximateAgeOfOldestMessage Maximum 300 1 ${ANY_BREACH} 900 notBreaching`,
    `Crawlio ${PUBLISHING_AGE_METRIC} Maximum 300 1 ${ANY_BREACH} 3600 notBreaching`,
    ...['ExecutionsFailed', 'ExecutionsTimedOut', 'ExecutionsAborted'].flatMap((metric) =>
        [1, 2].map(() => `AWS/States ${metric} Sum 300 1 ${ANY_BREACH} 0 notBreaching`)
    )
].sort();

function summaryOf({ properties }: TemplateResource): string {
    const { Namespace, MetricName, Statistic, Period, EvaluationPeriods, ComparisonOperator, Threshold, TreatMissingData } = properties;

    return [Namespace, MetricName, Statistic, Period, EvaluationPeriods, ComparisonOperator, Threshold, TreatMissingData].join(' ');
}

function alarmsOf(fixture: CrawlioFixture, crawlio: Crawlio): TemplateResource[] {
    return crawlio.node
        .findAll()
        .filter((construct): construct is CfnAlarm => construct instanceof CfnAlarm)
        .map((alarm) => fixture.resourceFor(alarm.ref));
}

function notifiedBy(alarm: TemplateResource): string[] {
    return listOf(alarm.properties.AlarmActions).map(canonicalForm);
}

function identityOf({ properties }: TemplateResource): string {
    return `${properties.Namespace} ${properties.MetricName} ${JSON.stringify(properties.Dimensions ?? [])}`;
}

describe('Crawlio alarm edge cases', () => {
    it('creates one alarm for each failure signal with the statistic, period and threshold that fits it', () => {
        const fixture = createFixture();

        expect(fixture.resources.ofType(ALARM_TYPE).map(summaryOf).sort()).toEqual(EXPECTED_ALARMS);
    });

    it('leaves alarm names to CloudFormation so that two crawlios cannot collide', () => {
        const { template } = createFixture();

        template.allResourcesProperties(ALARM_TYPE, { AlarmName: Match.absent() });
    });

    it('notifies only on alarm, never on recovery or missing data, with a topic or without', () => {
        const withTopic = createFixture((stack) => ({ alarmTopic: new Topic(stack, 'AlarmTopic') }));
        const withoutTopic = createFixture();

        for (const { template } of [withTopic, withoutTopic]) {
            template.allResourcesProperties(ALARM_TYPE, { OKActions: Match.absent(), InsufficientDataActions: Match.absent() });
        }
    });

    it('notifies an imported topic from every alarm', () => {
        const fixture = createFixture((stack) => ({ alarmTopic: Topic.fromTopicArn(stack, 'ImportedTopic', IMPORTED_TOPIC_ARN) }));

        const notified = fixture.resources.ofType(ALARM_TYPE).map(notifiedBy);

        expect(notified).toEqual(notified.map(() => [IMPORTED_TOPIC_ARN]));
    });

    describe('with three crawlios in one stack', () => {
        function createCrawlios(): { fixture: CrawlioFixture; crawlios: Crawlio[]; topics: (Topic | undefined)[] } {
            const fixture = createFixture();
            const firstTopic = new Topic(fixture.stack, 'FirstTopic');
            const secondTopic = new Topic(fixture.stack, 'SecondTopic');
            const withFirstTopic = fixture.addCrawlio('WithFirstTopic', { alarmTopic: firstTopic });
            const withSecondTopic = fixture.addCrawlio('WithSecondTopic', { alarmTopic: secondTopic });

            return { fixture, crawlios: [fixture.crawlio, withFirstTopic, withSecondTopic], topics: [undefined, firstTopic, secondTopic]};
        }

        it('has eleven alarms for each crawlio', () => {
            const { fixture, crawlios } = createCrawlios();

            expect(crawlios.map((crawlio) => alarmsOf(fixture, crawlio).length)).toEqual([ALARMS_PER_CRAWLIO, ALARMS_PER_CRAWLIO, ALARMS_PER_CRAWLIO]);
        });

        it('notifies each crawlio only of its own topic and a crawlio without one of nothing', () => {
            const { fixture, crawlios, topics } = createCrawlios();

            const notified = crawlios.map((crawlio) => alarmsOf(fixture, crawlio).map(notifiedBy));

            expect(notified).toEqual(
                topics.map((topic) => Array.from({ length: ALARMS_PER_CRAWLIO }, () => (topic === undefined ? [] : [fixture.canonical(topic.topicArn)])))
            );
        });

        it('watches distinct resources for every alarm of every crawlio except the publishing receipts of the shared state', () => {
            const { fixture } = createCrawlios();

            const watched = fixture.resources.ofType(ALARM_TYPE).filter(({ properties }) => properties.MetricName !== PUBLISHING_AGE_METRIC);
            const identities = watched.map(identityOf);

            expect(new Set(identities).size).toBe(identities.length);
            expect(identities).toHaveLength(30);
        });

        it('watches the shared objects table once for each crawlio', () => {
            const { fixture } = createCrawlios();

            const publishingAlarms = fixture.resources.ofType(ALARM_TYPE).filter(({ properties }) => properties.MetricName === PUBLISHING_AGE_METRIC);

            expect(publishingAlarms).toHaveLength(3);
            expect(new Set(publishingAlarms.map(identityOf)).size).toBe(1);
        });
    });
});
