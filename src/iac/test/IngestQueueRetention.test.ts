import { createFixture, CrawlioFixture } from './support/CrawlioFixture';
import { INGEST_HANDLER } from './support/CrawlioFunctions';
import { asNumber, asObject } from './support/TemplateJson';

const MAXIMUM_RETENTION_SECONDS = 1209600;
const EXPECTED_MAX_RECEIVE_COUNT = 10;
const RECEIVES_BEFORE_VISIBILITY_EXPIRES = 6;

function ingestTimeoutOf(fixture: CrawlioFixture): number {
    return asNumber(fixture.resources.functionHandledBy(INGEST_HANDLER).properties.Timeout);
}

function batchingWindowOf(fixture: CrawlioFixture): number {
    const mapping = fixture.resources.only('AWS::Lambda::EventSourceMapping');

    return mapping.properties.MaximumBatchingWindowInSeconds === undefined ? 0 : asNumber(mapping.properties.MaximumBatchingWindowInSeconds);
}

describe('Ingest queue retention and redrive', () => {
    it('keeps ingest messages for 1209600 seconds', () => {
        const fixture = createFixture();

        expect(fixture.resources.ingestQueue().properties.MessageRetentionPeriod).toBe(MAXIMUM_RETENTION_SECONDS);
    });

    it('keeps dead letters for 1209600 seconds', () => {
        const fixture = createFixture();

        expect(fixture.resources.deadLetterQueue().properties.MessageRetentionPeriod).toBe(MAXIMUM_RETENTION_SECONDS);
    });

    it('dead-letters a message after ten failed receives', () => {
        const fixture = createFixture();

        const redrivePolicy = asObject(fixture.resources.ingestQueue().properties.RedrivePolicy);

        expect(redrivePolicy.maxReceiveCount).toBe(EXPECTED_MAX_RECEIVE_COUNT);
    });

    it('dead-letters into the dead-letter queue', () => {
        const fixture = createFixture();
        const { resources } = fixture;

        const { deadLetterTargetArn } = asObject(resources.ingestQueue().properties.RedrivePolicy);

        expect(deadLetterTargetArn).toEqual(resources.arnOf(resources.deadLetterQueue()));
    });

    it('hides a received message for at least six invocation timeouts plus the batching window', () => {
        const fixture = createFixture();

        const visibilityTimeout = asNumber(fixture.resources.ingestQueue().properties.VisibilityTimeout);

        expect(visibilityTimeout).toBeGreaterThanOrEqual(RECEIVES_BEFORE_VISIBILITY_EXPIRES * ingestTimeoutOf(fixture) + batchingWindowOf(fixture));
    });
});
