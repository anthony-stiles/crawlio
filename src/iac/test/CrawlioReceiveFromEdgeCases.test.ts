import { ACCOUNT_ID_REFERENCE } from './support/CrawlioContract';
import { s3SendersOf, trustedSourceConditions } from './support/S3Senders';
import { asObject, asText, listOf } from './support/TemplateJson';
import { CrawlioFixture, createFixture } from './support/CrawlioFixture';

const NOTIFICATIONS_TYPE = 'Custom::S3BucketNotifications';
const SOURCE_EVENT_TYPES_PER_PREFIX = 3;

function attempt(action: () => void): void {
    try {
        action();
    } catch {
        return;
    }
}

function ruleFilterPrefixesOf(fixture: CrawlioFixture): string[] {
    const configuration = asObject(fixture.resources.only(NOTIFICATIONS_TYPE).properties.NotificationConfiguration);

    return listOf(configuration.QueueConfigurations).map((rule) => {
        const [filterRule] = listOf(asObject(asObject(asObject(rule).Filter).Key).FilterRules);

        return asText(asObject(filterRule).Value);
    });
}

function overlappingPrefixesOf(prefixes: readonly string[]): string[] {
    const distinct = [...new Set(prefixes)];

    return distinct.filter((prefix) => distinct.some((other) => other !== prefix && prefix.startsWith(other)));
}

describe('Crawlio receiveFrom edge cases', () => {
    it('does not emit the same notification rule twice when called twice for one bucket and prefix', () => {
        const fixture = createFixture();

        fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
        attempt(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/'));

        const rules = fixture.resources.notificationRulesOf(fixture.resources.only(NOTIFICATIONS_TYPE));
        expect(new Set(rules).size).toBe(rules.length);
        expect(rules).toHaveLength(SOURCE_EVENT_TYPES_PER_PREFIX);
    });

    it('does not leave one prefix of a bucket inside another, which S3 rejects as overlapping', () => {
        const fixture = createFixture();

        fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/');
        attempt(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/'));

        expect(overlappingPrefixesOf(ruleFilterPrefixesOf(fixture))).toEqual([]);
    });

    it('keeps disjoint prefixes of one bucket as separate sets of rules', () => {
        const fixture = createFixture();

        fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
        fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/rates/');

        expect(ruleFilterPrefixesOf(fixture).sort()).toEqual([
            ...Array(SOURCE_EVENT_TYPES_PER_PREFIX).fill('lake/inventory/'),
            ...Array(SOURCE_EVENT_TYPES_PER_PREFIX).fill('lake/rates/')
        ]);
    });

    it('does not emit the same S3 sender statement twice when called twice for one bucket and prefix', () => {
        const fixture = createFixture();

        fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/');
        attempt(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/'));

        expect(s3SendersOf(fixture).size).toBe(1);
    });

    it('keeps the trust conditions of the bucket when an overlapping prefix is rejected', () => {
        const fixture = createFixture();
        const lakeBucketArn = fixture.canonical(fixture.lakeBucket.bucketArn);

        fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/');
        attempt(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/inventory/'));

        expect(s3SendersOf(fixture).all.map((statement) => statement.conditionsByOperator)).toEqual([
            trustedSourceConditions(lakeBucketArn, ACCOUNT_ID_REFERENCE)
        ]);
    });
});
