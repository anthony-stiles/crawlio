import { Duration } from 'aws-cdk-lib';
import { Schedule } from 'aws-cdk-lib/aws-events';
import { createFixture } from './support/CrawlioFixture';
import { scheduleDeadLetterQueueOf, scheduleRuleOf, scheduleTargetOf } from './support/ScheduleRule';
import { asNumber, canonicalForm } from './support/TemplateJson';

const FOURTEEN_DAYS = Duration.days(14).toSeconds();
const EVENT_BRIDGE_SERVICE = 'events.amazonaws.com';

describe('Reconcile schedule fault tolerance', () => {
    describe('the rule target', () => {
        it('retries a failed delivery three times', () => {
            const fixture = createFixture();

            const { RetryPolicy } = scheduleTargetOf(fixture);

            expect(RetryPolicy).toMatchObject({ MaximumRetryAttempts: 3 });
        });

        it('gives up on an event after one hour', () => {
            const fixture = createFixture();

            const { RetryPolicy } = scheduleTargetOf(fixture);

            expect(RetryPolicy).toMatchObject({ MaximumEventAgeInSeconds: Duration.hours(1).toSeconds() });
        });

        it('keeps the retry policy and the dead-letter queue with a schedule of the caller', () => {
            const fixture = createFixture({ reconcileSchedule: Schedule.cron({ hour: '3', minute: '0' }) });

            const target = scheduleTargetOf(fixture);

            expect(target).toHaveProperty('RetryPolicy');
            expect(target).toHaveProperty('DeadLetterConfig');
        });

        it('dead-letters to a queue that is neither the ingest queue nor its dead-letter queue', () => {
            const fixture = createFixture();
            const { resources } = fixture;

            const scheduleQueue = scheduleDeadLetterQueueOf(fixture);

            expect(scheduleQueue.type).toBe('AWS::SQS::Queue');
            expect(scheduleQueue.logicalId).not.toBe(resources.ingestQueue().logicalId);
            expect(scheduleQueue.logicalId).not.toBe(resources.deadLetterQueue().logicalId);
        });
    });

    describe('the schedule dead-letter queue', () => {
        it('is encrypted with an SQS-managed key', () => {
            const fixture = createFixture();

            expect(scheduleDeadLetterQueueOf(fixture).properties).toMatchObject({ SqsManagedSseEnabled: true });
        });

        it('keeps messages for 14 days', () => {
            const fixture = createFixture();

            const retention = asNumber(scheduleDeadLetterQueueOf(fixture).properties.MessageRetentionPeriod);

            expect(retention).toBe(FOURTEEN_DAYS);
        });

        it('denies every action over insecure transport', () => {
            const fixture = createFixture();
            const queue = scheduleDeadLetterQueueOf(fixture);

            const insecureTransportDenials = fixture.resources
                .queuePolicyStatements(queue)
                .denied.where((statement) => statement.conditionValues('Bool', 'aws:SecureTransport').includes('false'));

            expect(insecureTransportDenials.actions).toEqual(['sqs:*']);
            expect(insecureTransportDenials.resources).toEqual([canonicalForm(fixture.resources.arnOf(queue))]);
        });

        it('is the third queue next to the ingest queue and its dead-letter queue', () => {
            const fixture = createFixture();

            expect(fixture.resources.ofType('AWS::SQS::Queue')).toHaveLength(3);
        });

        it('has no redrive policy of its own', () => {
            const fixture = createFixture();

            expect(scheduleDeadLetterQueueOf(fixture).properties).not.toHaveProperty('RedrivePolicy');
        });

        it('lets EventBridge send messages to it only for events of the schedule rule', () => {
            const fixture = createFixture();
            const queue = scheduleDeadLetterQueueOf(fixture);
            const rule = scheduleRuleOf(fixture);

            const senders = fixture.resources
                .queuePolicyStatements(queue)
                .allowed.where((statement) => statement.principalServices.includes(EVENT_BRIDGE_SERVICE));

            expect(senders.size).toBe(1);
            expect(senders.all[0].grants('sqs:SendMessage')).toBe(true);
            expect(senders.resources).toEqual([canonicalForm(fixture.resources.arnOf(queue))]);
            expect(senders.all[0].conditionValuesUnderAnyOperator('aws:SourceArn')).toEqual([canonicalForm(fixture.resources.arnOf(rule))]);
        });
    });
});
