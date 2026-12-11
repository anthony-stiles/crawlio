import { App, CfnParameter, Duration, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState, CrawlioStateProps } from '../lib';
import { ARCHIVE_BUCKET_NAME, CrawlioFixture, createFixtureWithState } from './support/CrawlioFixture';
import { INGEST_HANDLER, PLAN_TABLE_HANDLER } from './support/CrawlioFunctions';
import { CrawlioResources } from './support/CrawlioResources';
import { JsonObject, asObject, canonicalForm, listOf } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

type RetentionFactory = (stack: Stack) => Duration;

const OVERSIZED_ARCHIVE_PREFIXES: readonly (readonly [string, string])[] = [
    ['1025 byte', `${'a'.repeat(1024)}/`],
    ['1027 byte, 513 character', `${'é'.repeat(513)}/`]
];
const UNUSUAL_ARCHIVE_PREFIXES = ['a//b/', ' crawlio/', 'my archive/', 'données/', 'a=b/', 'segment/'.repeat(25)];
const PREFIXES_NAMED_LIKE_FOLDERS = ['versions/', 'snapshots/', 'reconcile/', 'crawlio/versions/', 'versions/versions/'];
const SAME_AS_ONE_DAY: readonly (readonly [string, Duration, number])[] = [
    ['1440 minutes', Duration.minutes(1440), 1],
    ['86400 seconds', Duration.seconds(86400), 1],
    ['86400000 milliseconds', Duration.millis(86400000), 1],
    ['an ISO 8601 duration of 24 hours', Duration.parse('PT24H'), 1],
    ['2880 minutes', Duration.minutes(2880), 2],
    ['172800000 milliseconds', Duration.millis(172800000), 2],
    ['an ISO 8601 duration of 7 days', Duration.parse('P7D'), 7],
    ['36500 days', Duration.days(36500), 36500]
];
const NEAR_MISSES: readonly (readonly [string, Duration])[] = [
    ['1 millisecond', Duration.millis(1)],
    ['1 millisecond short of a day', Duration.millis(86399999)],
    ['1 millisecond over a day', Duration.millis(86400001)],
    ['1 millisecond short of two days', Duration.millis(172799999)],
    ['47 hours', Duration.hours(47)],
    ['a day and a half', Duration.days(1.5)]
];
const TOKEN_RETENTIONS: readonly (readonly [string, RetentionFactory])[] = [
    ['days', (stack) => Duration.days(retentionParameter(stack))],
    ['milliseconds', (stack) => Duration.millis(retentionParameter(stack))]
];

function retentionParameter(stack: Stack): number {
    return new CfnParameter(stack, 'RetentionAmount', { type: 'Number' }).valueAsNumber;
}

function newStack(): Stack {
    return new Stack(new App(), 'TestStack');
}

function lifecycleRulesOf(props: CrawlioStateProps): JsonObject[] {
    const stack = newStack();
    new CrawlioState(stack, 'State', props);
    const { LifecycleConfiguration: configuration } = new CrawlioResources(Template.fromStack(stack)).only('AWS::S3::Bucket').properties;

    return listOf(asObject(configuration).Rules).map(asObject);
}

function messageOfRejected(props: CrawlioStateProps): string {
    return messageThrownBy(() => new CrawlioState(newStack(), 'State', props));
}

function createFixtureArchivingUnder(archivePrefix: string): CrawlioFixture {
    return createFixtureWithState((stack) =>
        new CrawlioState(stack, 'State', { archiveBucket: Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME), archivePrefix })
    );
}

function archiveUriOf(fixture: CrawlioFixture): string {
    const { resources } = fixture;

    return canonicalForm(resources.environmentOf(resources.functionHandledBy(INGEST_HANDLER)).CRAWLIO_ARCHIVE_URI);
}

function writableBy(fixture: CrawlioFixture, handler: string): string[] {
    return fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:PutObject').resources;
}

function archiveObjectsAt(fixture: CrawlioFixture, path: string): string {
    return fixture.canonical(fixture.archiveBucket.arnForObjects(path));
}

describe('archive layout edge cases', () => {
    describe('version export retention', () => {
        it.each(SAME_AS_ONE_DAY)('expires version exports after whole days when it is %s', (_label, versionExportRetention, days) => {
            const rules = lifecycleRulesOf({ versionExportRetention });

            expect(rules).toMatchObject([{ ExpirationInDays: days }]);
            expect(Number.isInteger(rules[0].ExpirationInDays)).toBe(true);
        });

        it.each(NEAR_MISSES)('rejects %s naming the property', (_label, versionExportRetention) => {
            expect(messageOfRejected({ versionExportRetention })).toMatch(/versionExportRetention/);
        });

        it.each(TOKEN_RETENTIONS)('rejects an unresolved retention measured in %s naming the property', (_unit, create) => {
            const stack = newStack();
            const versionExportRetention = create(stack);

            expect(() => new CrawlioState(stack, 'State', { versionExportRetention })).toThrow(/versionExportRetention/);
        });

        it.each(PREFIXES_NAMED_LIKE_FOLDERS)('never lets the rule reach the snapshots or reconcile folders under %s', (archivePrefix) => {
            const rules = lifecycleRulesOf({ archivePrefix, versionExportRetention: Duration.days(7) });

            const reached = rules.filter((rule) =>
                [`${archivePrefix}snapshots/`, `${archivePrefix}reconcile/`].some((folder) => folder.startsWith(String(rule.Prefix)))
            );

            expect(rules).toMatchObject([{ Prefix: `${archivePrefix}versions/` }]);
            expect(reached).toEqual([]);
        });
    });

    describe('a bucket supplied by the caller', () => {
        it.each(NEAR_MISSES)('reports the lifecycle rule rather than the retention when it is %s', (_label, versionExportRetention) => {
            const archiveBucket = Bucket.fromBucketName(newStack(), 'SuppliedArchive', ARCHIVE_BUCKET_NAME);

            const message = messageOfRejected({ archiveBucket, versionExportRetention });

            expect(message).toMatch(/manage lifecycle on your own bucket/);
            expect(message).not.toMatch(/whole number of days/);
        });
    });

    describe('archive prefixes longer than an S3 key can be', () => {
        it.each(OVERSIZED_ARCHIVE_PREFIXES)('rejects a %s prefix naming the property', (_label, archivePrefix) => {
            expect(() => new CrawlioState(newStack(), 'State', { archivePrefix })).toThrow(/archivePrefix/);
        });
    });

    describe.each(UNUSUAL_ARCHIVE_PREFIXES)('the archive prefix %j', (archivePrefix) => {
        it('is the location the functions archive to and may write to', () => {
            const fixture = createFixtureArchivingUnder(archivePrefix);

            expect(archiveUriOf(fixture)).toBe(fixture.canonical(`s3://${ARCHIVE_BUCKET_NAME}/${archivePrefix}`));
            expect(writableBy(fixture, INGEST_HANDLER)).toEqual([archiveObjectsAt(fixture, `${archivePrefix}*`)]);
            expect(writableBy(fixture, PLAN_TABLE_HANDLER)).toEqual([archiveObjectsAt(fixture, `${archivePrefix}reconcile/*`)]);
        });

        it('is where the lifecycle rule looks for version exports', () => {
            const rules = lifecycleRulesOf({ archivePrefix, versionExportRetention: Duration.days(7) });

            expect(rules).toMatchObject([{ Prefix: `${archivePrefix}versions/` }]);
        });
    });
});
