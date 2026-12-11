import { App, Stack } from 'aws-cdk-lib';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { BucketListings, prefixesWithWildcardForms } from './support/BucketListings';
import { CrawlioFixture, FixtureOverrides, createFixture } from './support/CrawlioFixture';
import { CRAWLIO_FUNCTIONS, LIST_TABLES_HANDLER, SUMMARIZE_RUN_HANDLER } from './support/CrawlioFunctions';
import { bucketLocations, repeated, tablePrefixes } from './support/EdgeCaseProps';
import { ExampleStackResources } from './support/ExampleStackResources';
import { RuntimeRoles } from './support/RuntimeRoles';
import { canonicalForm } from './support/TemplateJson';

interface ListingScenario {
    readonly name: string;
    readonly overrides: FixtureOverrides;
}

const SOURCE_READING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name !== 'list_tables');
const SOURCE_FREE_HANDLERS = [LIST_TABLES_HANDLER, SUMMARIZE_RUN_HANDLER];
const MANY_PREFIX_COUNTS = [1, 9, 10, 11, 20, 21, 25];
const LARGEST_PREFIX_COUNT = 25;
const OVERLAPPING_PREFIX_COUNT = 3;
const BUCKET_COUNT = 12;
const PREFIXES_PER_BUCKET = 3;
const EXTRA_LAKE_NAME = 'example-extra-lake';
const EXAMPLE_LAKE_NAME = 'example-lake';
const EXAMPLE_LAKE_PREFIXES = ['lake/inventory/', 'lake/rates/', 'lake/customers/'];

function extraLake(stack: Stack): IBucket {
    return Bucket.fromBucketName(stack, 'ExtraLake', EXTRA_LAKE_NAME);
}

function lakePrefixes(prefixes: readonly string[]): FixtureOverrides {
    return (stack) => ({ dataLocations: [{ bucket: extraLake(stack), prefixes }]});
}

function lakeInTwoLocations(first: readonly string[], second: readonly string[]): FixtureOverrides {
    return (stack) => {
        const bucket = extraLake(stack);

        return {
            dataLocations: [
                { bucket, prefixes: first },
                { bucket, prefixes: second }
            ]
        };
    };
}

function manyPrefixesBesideOne(): FixtureOverrides {
    return (stack) => ({
        dataLocations: [
            { bucket: extraLake(stack), prefixes: tablePrefixes(LARGEST_PREFIX_COUNT) },
            { bucket: Bucket.fromBucketName(stack, 'SingleLake', 'example-single-lake'), prefixes: ['single/']}
        ]
    });
}

function bucketArnOf(bucketName: string): string {
    const probe = new Stack(new App(), 'ArnProbe');

    return canonicalForm(probe.resolve(Bucket.fromBucketName(probe, 'Bucket', bucketName).bucketArn));
}

function listingsOfAttempt(create: () => CrawlioFixture): BucketListings | undefined {
    try {
        return BucketListings.of(create().resources.allStatements());
    } catch {
        return undefined;
    }
}

function overlappingLocations(): FixtureOverrides {
    const prefixes = tablePrefixes(LARGEST_PREFIX_COUNT);
    const secondStart = Math.ceil(LARGEST_PREFIX_COUNT / 2);

    return lakeInTwoLocations(prefixes.slice(0, secondStart + OVERLAPPING_PREFIX_COUNT), prefixes.slice(secondStart));
}

const SCENARIOS: readonly ListingScenario[] = [
    { name: 'the default data locations', overrides: {}},
    { name: 'nested prefixes', overrides: lakePrefixes(['lake/', 'lake/inventory/']) },
    { name: 'a prefix without a trailing slash', overrides: lakePrefixes(['lake/inv']) },
    { name: 'a prefix listed three times', overrides: lakePrefixes(['lake/a/', 'lake/a/', 'lake/a/']) },
    { name: 'one bucket in two locations that share a prefix', overrides: lakeInTwoLocations(['lake/a/', 'lake/b/'], ['lake/b/', 'lake/c/']) },
    { name: `${BUCKET_COUNT} buckets with ${PREFIXES_PER_BUCKET} prefixes each`, overrides: (stack) => ({ dataLocations: bucketLocations(stack, BUCKET_COUNT, PREFIXES_PER_BUCKET) }) },
    ...MANY_PREFIX_COUNTS.map((count) => ({ name: `${count} prefixes in one bucket`, overrides: lakePrefixes(tablePrefixes(count)) })),
    { name: `${LARGEST_PREFIX_COUNT} prefixes each listed twice`, overrides: lakePrefixes(repeated(tablePrefixes(LARGEST_PREFIX_COUNT), 2)) },
    {
        name: `${LARGEST_PREFIX_COUNT} prefixes split over two locations of one bucket with ${OVERLAPPING_PREFIX_COUNT} in common`,
        overrides: overlappingLocations()
    },
    { name: 'many prefixes in one bucket beside a bucket with a single prefix', overrides: manyPrefixesBesideOne() }
];

describe('listing the source buckets', () => {
    describe('in the default fixture', () => {
        it.each(SOURCE_READING_FUNCTIONS)('lists the lake and landing buckets for the $name function under exactly their prefixes and wildcard forms', ({ handler }) => {
            const fixture = createFixture();

            const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

            expect(listings.prefixesByBucket).toEqual({
                [fixture.canonical(fixture.lakeBucket.bucketArn)]: ['lake/inventory/', 'lake/inventory/*', 'lake/rates/', 'lake/rates/*'],
                [fixture.canonical(fixture.landingBucket.bucketArn)]: ['landing/', 'landing/*']
            });
        });
    });

    describe.each(SCENARIOS)('with $name', ({ overrides }) => {
        let fixture: CrawlioFixture;

        beforeAll(() => {
            fixture = createFixture(overrides);
        });

        it.each(SOURCE_READING_FUNCTIONS)('lists every data bucket for the $name function under exactly its prefixes and their wildcard forms', ({ handler }) => {
            const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

            expect(listings.prefixesByBucket).toEqual(fixture.grantsOf().listedPrefixesByBucket);
        });

        it.each(SOURCE_READING_FUNCTIONS)('lists no bucket besides the data buckets for the $name function', ({ handler }) => {
            const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

            expect(listings.buckets).toEqual(Object.keys(fixture.grantsOf().listedPrefixesByBucket).sort());
        });

        it.each(SOURCE_READING_FUNCTIONS)('puts no prefix value of the $name function into a bucket listing twice', ({ handler }) => {
            const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

            expect(listings.repeatedPrefixValues).toEqual([]);
        });

        it.each(SOURCE_FREE_HANDLERS)('lets the %s function list no bucket', (handler) => {
            const listings = BucketListings.of(fixture.resources.permissionsOfFunction(handler).allowed);

            expect(listings.size).toBe(0);
        });

        it('lets neither state machine list a bucket', () => {
            const listing = new RuntimeRoles(fixture.resources).stateMachines.map(({ permissions }) => BucketListings.of(permissions.allowed).size);

            expect(listing).toEqual([0, 0]);
        });

        describe('every ListBucket allow in the template', () => {
            it('exists', () => {
                expect(BucketListings.of(fixture.resources.allStatements()).size).toBeGreaterThan(0);
            });

            it('carries a StringLike s3:prefix condition', () => {
                expect(BucketListings.of(fixture.resources.allStatements()).withoutPrefixCondition).toEqual([]);
            });

            it('never lists a bare * prefix', () => {
                expect(BucketListings.of(fixture.resources.allStatements()).withBareWildcardPrefix).toEqual([]);
            });

            it('is on exactly one bucket ARN', () => {
                expect(BucketListings.of(fixture.resources.allStatements()).notOnExactlyOneBucketArn).toEqual([]);
            });
        });
    });

    describe('with an empty data prefix', () => {
        it('rejects it or never lists a bare * prefix', () => {
            const listings = listingsOfAttempt(() => createFixture(lakePrefixes([''])));

            expect(listings?.withBareWildcardPrefix ?? []).toEqual([]);
        });
    });

    describe('in the example stack', () => {
        let example: ExampleStackResources;
        let roles: RuntimeRoles;

        beforeAll(() => {
            example = ExampleStackResources.synthesize('sourceBucketListing');
            roles = new RuntimeRoles(example.resources);
        });

        afterAll(() => {
            example.remove();
        });

        it.each(SOURCE_READING_FUNCTIONS)('lists the lake bucket for the $name function under exactly its prefixes and their wildcard forms', ({ handler }) => {
            const listings = BucketListings.of(roles.functionHandledBy(handler).permissions.allowed);

            expect(listings.prefixesByBucket).toEqual({ [bucketArnOf(EXAMPLE_LAKE_NAME)]: prefixesWithWildcardForms(EXAMPLE_LAKE_PREFIXES) });
        });

        it.each(SOURCE_FREE_HANDLERS)('lets the %s function list no bucket', (handler) => {
            expect(BucketListings.of(roles.functionHandledBy(handler).permissions.allowed).size).toBe(0);
        });

        it('lets neither state machine list a bucket', () => {
            expect(roles.stateMachines.map(({ permissions }) => BucketListings.of(permissions.allowed).size)).toEqual([0, 0]);
        });

        it('conditions every ListBucket allow in the template on a StringLike s3:prefix', () => {
            const listings = BucketListings.of(example.resources.allStatements());

            expect(listings.size).toBeGreaterThan(0);
            expect(listings.withoutPrefixCondition).toEqual([]);
            expect(listings.withBareWildcardPrefix).toEqual([]);
            expect(listings.notOnExactlyOneBucketArn).toEqual([]);
        });
    });
});
