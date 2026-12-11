import schema from '../schema/crawlio-config.schema.json';
import { ConfigValidator } from '../src';
import { S3BucketName } from '../src/S3BucketName';
import { JsonObject, JsonValue, documentWith, documentWithout } from './support/ConfigDocument';
import { documentWithTables, parquetTable } from './support/TableDocuments';
import { errorAt, errorWithin, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface BucketUnderTest {
    readonly description: string;
    readonly bucket: string;
}

interface BucketWithViolation extends BucketUnderTest {
    readonly violation: string;
}

interface LocationUnderTest {
    readonly description: string;
    readonly location: string;
}

interface TablePosition {
    readonly table: string;
    readonly index: number;
}

interface MalformedValue {
    readonly description: string;
    readonly value: JsonValue;
}

interface SchemaProblemBesideABucket {
    readonly description: string;
    readonly build: (index: number) => JsonObject;
}

interface OverlappingLocations {
    readonly description: string;
    readonly locations: readonly string[];
}

interface PairsAmongLocations {
    readonly description: string;
    readonly locations: readonly string[];
    readonly badBucketIndexes: readonly number[];
    readonly earlierGoodIndex: number;
    readonly laterGoodIndex: number;
}

const ARABIC_INDIC_DIGIT_ONE = '\u0661';
const LATIN_SMALL_A_WITH_DIAERESIS = '\u00e4';
const MAX_BUCKET_LENGTH = 63;
const MAX_NESTING_DEPTH = 64;
const LENGTH_VIOLATION = 'must be 3 to 63 characters long';
const SHAPE_VIOLATION = 'must use only lowercase letters, digits, dots and hyphens, and start and end with a letter or digit';
const DOT_NEXT_TO_HYPHEN_VIOLATION = 'must not have a dot next to a hyphen';
const ADJACENT_DOTS_VIOLATION = 'must not contain adjacent dots';
const BUCKET_ERROR_MARKER = 'invalid S3 bucket name';
const PATTERN_ERROR = 'must match pattern';
const NESTING_ERROR = '/: nested deeper than 64 levels';
const NOT_PLAIN_JSON_ERROR = '/notes: must be a plain JSON object';
const LOCATION_PATTERN = '^s3://[^/]+/([^/]+/)*$';
const FORMER_LOCATION_PATTERN = new RegExp('^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/([^/]+/)*$', 'u');
const NEIGHBOUR_LOCATIONS = ['s3://example-archive/lake/first/', 's3://example-staging/lake/second/'];
const INVALID_BUCKET = 'my.-bucket';
const BAD_BUCKET = 'BAD';
const BAD_BUCKET_ROOT = 's3://BAD/';
const BAD_BUCKET_PREFIX = 's3://BAD/x/';
const GOOD_BUCKET_PREFIX = 's3://good-bucket/a/';
const GOOD_BUCKET_NESTED_PREFIX = 's3://good-bucket/a/b/';

const validator = new ConfigValidator();

const TABLE_POSITIONS: TablePosition[] = [
    { table: 'the first table', index: 0 },
    { table: 'the second table', index: 1 }
];

const BUCKETS_THE_FORMER_PATTERN_REJECTED: BucketWithViolation[] = [
    { description: 'a capitalised bucket', bucket: 'Example-Lake', violation: SHAPE_VIOLATION },
    { description: 'an upper case bucket', bucket: 'EXAMPLE', violation: SHAPE_VIOLATION },
    { description: 'a bucket with an underscore', bucket: 'example_lake', violation: SHAPE_VIOLATION },
    { description: 'a one character bucket', bucket: 'a', violation: LENGTH_VIOLATION },
    { description: 'a two character bucket', bucket: 'ab', violation: LENGTH_VIOLATION },
    { description: 'a 64 character bucket', bucket: 'a'.repeat(MAX_BUCKET_LENGTH + 1), violation: LENGTH_VIOLATION },
    { description: 'a 255 character bucket', bucket: 'a'.repeat(255), violation: LENGTH_VIOLATION },
    { description: 'a bucket starting with a hyphen', bucket: '-lake', violation: SHAPE_VIOLATION },
    { description: 'a bucket ending with a hyphen', bucket: 'lake-', violation: SHAPE_VIOLATION },
    { description: 'a bucket starting with a dot', bucket: '.lake', violation: SHAPE_VIOLATION },
    { description: 'a bucket ending with a dot', bucket: 'lake.', violation: SHAPE_VIOLATION },
    { description: 'a bucket ending with a dot and a hyphen', bucket: 'a.-', violation: SHAPE_VIOLATION },
    { description: 'a bucket ending with an Arabic-Indic digit', bucket: `lake${ARABIC_INDIC_DIGIT_ONE}`, violation: SHAPE_VIOLATION },
    { description: 'a bucket with an accented letter', bucket: `l${LATIN_SMALL_A_WITH_DIAERESIS}ke`, violation: SHAPE_VIOLATION }
];

const BUCKETS_WITH_A_DOT_NEXT_TO_A_HYPHEN: BucketUnderTest[] = [
    { description: 'a bucket with a hyphen before a dot', bucket: 'my-.bucket' },
    { description: 'a bucket with a dot before a hyphen', bucket: 'my.-bucket' },
    { description: 'the shortest bucket with a hyphen before a dot', bucket: 'a-.b' },
    { description: 'the shortest bucket with a dot before a hyphen', bucket: 'a.-b' },
    { description: 'a bucket with a hyphen between two dots', bucket: 'a.-.b' },
    { description: 'a bucket with a dot between two hyphens', bucket: 'a-.-b' },
    { description: 'a bucket with the pair near the start', bucket: 'a-.bcdef' },
    { description: 'a bucket with the pair near the end', bucket: 'abcdef.-g' },
    { description: 'a bucket with several pairs', bucket: 'ab-.cd.-ef-.gh' },
    { description: 'a bucket with a hyphen run before a dot', bucket: 'a--.b' },
    { description: 'a bucket with a dot before a hyphen run', bucket: 'a.--b' },
    { description: 'a bucket with the pair after a single dot', bucket: 'example.lake-.bucket' },
    { description: 'a 63 character bucket with a hyphen before a dot', bucket: `${'a'.repeat(30)}-.${'b'.repeat(31)}` },
    { description: 'a 63 character bucket with a dot before a hyphen', bucket: `${'a'.repeat(30)}.-${'b'.repeat(31)}` }
];

const BUCKETS_WITH_ADJACENT_DOTS_BESIDE_A_HYPHEN: BucketUnderTest[] = [
    { description: 'a bucket with a hyphen before adjacent dots', bucket: 'a-..b' },
    { description: 'a bucket with a hyphen after adjacent dots', bucket: 'a..-b' },
    { description: 'a bucket with hyphens around adjacent dots', bucket: 'a-..-b' }
];

const BUCKETS_WITH_A_DOT_NEXT_TO_A_HYPHEN_AND_A_RESERVED_AFFIX: BucketUnderTest[] = [
    { description: 'a bucket starting with xn--', bucket: 'xn--lake-.bucket' },
    { description: 'a bucket starting with sthree-', bucket: 'sthree-my.-bucket' },
    { description: 'a bucket ending with -s3alias', bucket: 'my.-bucket-s3alias' },
    { description: 'a bucket ending with .mrap', bucket: 'my-.bucket.mrap' }
];

const BUCKETS_REJECTED_BY_BUCKET_RULE: BucketUnderTest[] = [
    { description: 'a bucket with adjacent dots', bucket: 'a..b' },
    ...BUCKETS_WITH_A_DOT_NEXT_TO_A_HYPHEN,
    { description: 'a bucket shaped like an IPv4 address', bucket: '192.168.1.10' },
    { description: 'the shortest bucket shaped like an IPv4 address', bucket: '1.2.3.4' },
    { description: 'a bucket shaped like an IPv4 address with groups above 255', bucket: '256.256.256.256' },
    { description: 'a bucket starting with xn--', bucket: 'xn--lake' },
    { description: 'a bucket starting with sthree-', bucket: 'sthree-lake' },
    { description: 'a bucket starting with amzn-s3-demo-', bucket: 'amzn-s3-demo-lake' },
    { description: 'a bucket ending with -s3alias', bucket: 'lake-s3alias' },
    { description: 'a bucket ending with --ol-s3', bucket: 'lake--ol-s3' },
    { description: 'a bucket ending with .mrap', bucket: 'lake.mrap' },
    { description: 'a bucket ending with --x-s3', bucket: 'lake--x-s3' },
    { description: 'a bucket ending with --table-s3', bucket: 'lake--table-s3' }
];

const ACCEPTED_BUCKETS: BucketUnderTest[] = [
    { description: 'a three character bucket', bucket: 'abc' },
    { description: 'a 63 character bucket', bucket: 'a'.repeat(MAX_BUCKET_LENGTH) },
    { description: 'a hyphenated bucket', bucket: 'example-lake' },
    { description: 'a bucket mixing a dot and a hyphen', bucket: 'a.b-c' },
    { description: 'a bucket mixing a hyphen and a dot', bucket: 'a-b.c' },
    { description: 'a bucket with a single dot', bucket: 'a.b' },
    { description: 'a bucket with a hyphen run', bucket: 'a--b' },
    { description: 'a bucket with a hyphen run of three', bucket: 'a---b' },
    { description: 'a bucket with a hyphen run inside', bucket: 'my--bucket' },
    { description: 'a bucket alternating dots and hyphens with letters between', bucket: 'a-b.c-d.e' },
    { description: 'a bucket with three numeric groups', bucket: '1.2.3' },
    { description: 'a bucket with five numeric groups', bucket: '1.2.3.4.5' },
    { description: 'a bucket shaped like an IPv4 address followed by a letter', bucket: '192.168.1.10a' },
    { description: 'a bucket with a four digit group before three more groups', bucket: '1234.1.1.1' },
    { description: 'a bucket starting with xn-', bucket: 'xn-lake' },
    { description: 'a bucket continuing past -s3alias', bucket: 'lake-s3aliasx' },
    { description: 'a bucket starting with s3alias-', bucket: 's3alias-lake' },
    { description: 'a bucket with .mrap in the middle', bucket: 'my.mrap.bucket' },
    { description: 'a bucket with digits at both ends', bucket: '0lake9' }
];

const BUCKET_ROOTS_THE_FORMER_PATTERN_REJECTED: BucketWithViolation[] = [
    { description: 'a capitalised bucket', bucket: 'Example-Lake', violation: SHAPE_VIOLATION },
    { description: 'a one character bucket', bucket: 'a', violation: LENGTH_VIOLATION },
    { description: 'a two character bucket', bucket: 'ab', violation: LENGTH_VIOLATION },
    { description: 'a bucket ending with a hyphen', bucket: 'lake-', violation: SHAPE_VIOLATION }
];

const BUCKET_ROOTS_REJECTED_BY_BUCKET_RULE: BucketUnderTest[] = [
    { description: 'a bucket ending with -s3alias', bucket: 'lake-s3alias' },
    { description: 'a bucket shaped like an IPv4 address', bucket: '192.168.1.10' },
    { description: 'a bucket with a hyphen before a dot', bucket: 'my-.bucket' },
    { description: 'a bucket with a dot before a hyphen', bucket: 'my.-bucket' }
];

const ACCEPTED_BUCKET_ROOTS: BucketUnderTest[] = [
    { description: 'a three character bucket', bucket: 'abc' },
    { description: 'a bucket mixing a dot and a hyphen', bucket: 'a.b-c' }
];

const LOCATIONS_OUTSIDE_THE_URI_SHAPE: LocationUnderTest[] = [
    { description: 'a location without a trailing slash', location: 's3://example-lake/lake/inventory' },
    { description: 'a bucket without a slash', location: 's3://example-lake' },
    { description: 'another scheme', location: 'gs://example-lake/lake/' },
    { description: 'an upper case scheme', location: 'S3://example-lake/lake/' },
    { description: 'a single slash after the scheme', location: 's3:/example-lake/lake/' },
    { description: 'no scheme', location: 'example-lake/lake/' },
    { description: 'an empty location', location: '' },
    { description: 'no bucket', location: 's3://' },
    { description: 'an empty bucket', location: 's3:///lake/' },
    { description: 'an empty bucket at the root', location: 's3:///' },
    { description: 'an empty first segment', location: 's3://example-lake//' },
    { description: 'an empty inner segment', location: 's3://example-lake/lake//inventory/' },
    { description: 'an empty last segment', location: 's3://example-lake/lake/inventory//' },
    { description: 'a leading space', location: ' s3://example-lake/lake/' },
    { description: 'a trailing line feed', location: 's3://example-lake/lake/\n' },
    { description: 'an invalid bucket and no trailing slash', location: 's3://Example-Lake/lake/inventory' },
    { description: 'an invalid bucket and no slash', location: 's3://ab' },
    { description: 'an invalid bucket and another scheme', location: 'gs://Example-Lake/lake/' },
    { description: 'an invalid bucket and an upper case scheme', location: 'S3://Example-Lake/lake/' },
    { description: 'an invalid bucket and an empty segment', location: 's3://Example..Lake/lake//inventory/' },
    { description: 'an invalid bucket and an empty first segment', location: 's3://my.-bucket//' }
];

const LOCATIONS_COMPARED_WITH_THE_FORMER_RULES: string[] = [
    ...ACCEPTED_BUCKETS.map(({ bucket }) => locationIn(bucket)),
    ...ACCEPTED_BUCKET_ROOTS.map(({ bucket }) => `s3://${bucket}/`),
    ...BUCKETS_THE_FORMER_PATTERN_REJECTED.map(({ bucket }) => locationIn(bucket)),
    ...BUCKET_ROOTS_THE_FORMER_PATTERN_REJECTED.map(({ bucket }) => `s3://${bucket}/`),
    ...BUCKETS_REJECTED_BY_BUCKET_RULE.map(({ bucket }) => locationIn(bucket)),
    ...BUCKET_ROOTS_REJECTED_BY_BUCKET_RULE.map(({ bucket }) => `s3://${bucket}/`),
    ...LOCATIONS_OUTSIDE_THE_URI_SHAPE.map(({ location }) => location),
    's3://example-lake/',
    's3://example-lake/lake/inventory/year=2026/',
    's3://abc/x y/',
    `s3://abc/${LATIN_SMALL_A_WITH_DIAERESIS}/`,
    's3://example-lake/la\nke/',
    's3://abc\n/lake/'
];

const MALFORMED_TABLE_ENTRIES: MalformedValue[] = [
    { description: 'a number', value: 5 },
    { description: 'null', value: null },
    { description: 'a string', value: 's3://my.-bucket/lake/' },
    { description: 'an empty array', value: []},
    { description: 'an array holding a table', value: [parquetTable('held', locationIn(INVALID_BUCKET))]}
];

const MALFORMED_LOCATIONS: MalformedValue[] = [
    { description: 'a number', value: 5 },
    { description: 'null', value: null },
    { description: 'an empty object', value: {}},
    { description: 'an array holding a bucket location', value: [locationIn(INVALID_BUCKET)]},
    { description: 'an object holding a bucket location', value: { location: locationIn(INVALID_BUCKET) }}
];

const MALFORMED_TABLE_LISTS: MalformedValue[] = [
    { description: 'a string', value: 'tables' },
    { description: 'a number', value: 5 },
    { description: 'null', value: null },
    { description: 'an empty array', value: []},
    { description: 'an object keyed like an array', value: { 0: parquetTable('held', locationIn(INVALID_BUCKET)) }},
    { description: 'an object holding a location', value: { location: locationIn(INVALID_BUCKET) }}
];

const OVERLAPPING_LOCATIONS_IN_A_BAD_BUCKET: OverlappingLocations[] = [
    { description: 'a bucket root followed by a prefix', locations: [BAD_BUCKET_ROOT, BAD_BUCKET_PREFIX]},
    { description: 'a prefix followed by the bucket root', locations: [BAD_BUCKET_PREFIX, BAD_BUCKET_ROOT]},
    { description: 'two identical bucket roots', locations: [BAD_BUCKET_ROOT, BAD_BUCKET_ROOT]}
];

const OVERLAPPING_GOOD_PAIR_AMONG_BAD_LOCATIONS: PairsAmongLocations[] = [
    {
        description: 'after the pair in the bad bucket',
        locations: [BAD_BUCKET_ROOT, BAD_BUCKET_PREFIX, GOOD_BUCKET_PREFIX, GOOD_BUCKET_NESTED_PREFIX],
        badBucketIndexes: [0, 1],
        earlierGoodIndex: 2,
        laterGoodIndex: 3
    },
    {
        description: 'before the pair in the bad bucket',
        locations: [GOOD_BUCKET_PREFIX, GOOD_BUCKET_NESTED_PREFIX, BAD_BUCKET_ROOT, BAD_BUCKET_PREFIX],
        badBucketIndexes: [2, 3],
        earlierGoodIndex: 0,
        laterGoodIndex: 1
    },
    {
        description: 'interleaved with the pair in the bad bucket',
        locations: [GOOD_BUCKET_PREFIX, BAD_BUCKET_ROOT, GOOD_BUCKET_NESTED_PREFIX, BAD_BUCKET_PREFIX],
        badBucketIndexes: [1, 3],
        earlierGoodIndex: 0,
        laterGoodIndex: 2
    }
];

const SCHEMA_PROBLEMS_BESIDE_A_BUCKET: SchemaProblemBesideABucket[] = [
    {
        description: 'an unsupported document version',
        build: (index) => ({ ...documentWithBucketInTable(index, INVALID_BUCKET), version: 2 })
    },
    {
        description: 'an unknown top-level property',
        build: (index) => ({ ...documentWithBucketInTable(index, INVALID_BUCKET), unexpected: true })
    },
    {
        description: 'an unsupported format in the same table',
        build: (index) => documentWithTables(...tablesWithBucketAt(index).map((tableConfig, position) => (position === index ? withUnsupportedFormat(tableConfig) : tableConfig)))
    },
    {
        description: 'an unsupported format in the other table',
        build: (index) => documentWithTables(...tablesWithBucketAt(index).map((tableConfig, position) => (position === index ? tableConfig : withUnsupportedFormat(tableConfig))))
    }
];

function locationPointer(index: number): string {
    return `/tables/${index}/location`;
}

function bucketErrorAt(pointer: string, bucket: string, violation: string): string {
    return `${pointer}: invalid S3 bucket name "${bucket}": ${violation}`;
}

function locationIn(bucket: string): string {
    return `s3://${bucket}/lake/inventory/`;
}

function documentWithLocations(locations: readonly string[]): JsonObject {
    return documentWithTables(...locations.map((location, index) => parquetTable(`table_${index}`, location)));
}

function documentWithBucketInTable(index: number, bucket: string): JsonObject {
    return documentWithLocations(NEIGHBOUR_LOCATIONS.map((neighbour, position) => (position === index ? locationIn(bucket) : neighbour)));
}

function documentWithLocationInTable(index: number, location: string): JsonObject {
    return documentWithLocations(NEIGHBOUR_LOCATIONS.map((neighbour, position) => (position === index ? location : neighbour)));
}

function tablesWithBucketAt(index: number): JsonObject[] {
    return NEIGHBOUR_LOCATIONS.map((neighbour, position) => parquetTable(`table_${position}`, position === index ? locationIn(INVALID_BUCKET) : neighbour));
}

function withUnsupportedFormat(tableConfig: JsonObject): JsonObject {
    return { ...tableConfig, format: { type: 'orc' }};
}

function nestedArrays(levels: number): JsonValue {
    return Array.from({ length: levels }).reduce<JsonValue>((value) => [value], 'leaf');
}

function bucketOf(location: string): string {
    const afterScheme = location.slice('s3://'.length);

    return afterScheme.slice(0, afterScheme.indexOf('/'));
}

function wasAcceptedByTheFormerRules(location: string): boolean {
    return FORMER_LOCATION_PATTERN.test(location) && new S3BucketName(bucketOf(location)).violation() === undefined;
}

function bucketErrorsIn(errors: readonly string[]): readonly string[] {
    return errors.filter((error) => error.includes(BUCKET_ERROR_MARKER));
}

function errorsBlamingAnythingElse(document: JsonObject, pointer: string): readonly string[] {
    return errorsOf(document).filter((error) => !error.startsWith(`${pointer}: `));
}

describe.each(TABLE_POSITIONS)('a bucket name in the location of $table', ({ index }) => {
    const pointer = locationPointer(index);

    it.each(BUCKETS_THE_FORMER_PATTERN_REJECTED)('rejects $description and names the bucket and the violation at that location', ({ bucket, violation }) => {
        const document = documentWithBucketInTable(index, bucket);

        expect(errorsOf(document)).toEqual([bucketErrorAt(pointer, bucket, violation)]);
    });

    it.each(BUCKETS_THE_FORMER_PATTERN_REJECTED)('reports no pattern error for $description', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expect(errorsOf(document).filter((error) => error.includes(PATTERN_ERROR))).toEqual([]);
    });

    it.each(BUCKETS_REJECTED_BY_BUCKET_RULE)('rejects $description and names the bucket', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expectErrorAt(document, pointer, bucket);
    });

    it.each(BUCKETS_REJECTED_BY_BUCKET_RULE)('blames nothing but that location for $description', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expect(errorsBlamingAnythingElse(document, pointer)).toEqual([]);
    });

    it.each(BUCKETS_WITH_A_DOT_NEXT_TO_A_HYPHEN)('reports only the dot next to a hyphen violation for $description', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expect(errorsOf(document)).toEqual([bucketErrorAt(pointer, bucket, DOT_NEXT_TO_HYPHEN_VIOLATION)]);
    });

    it.each(BUCKETS_WITH_ADJACENT_DOTS_BESIDE_A_HYPHEN)('keeps the adjacent dots violation for $description', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expect(errorsOf(document)).toEqual([bucketErrorAt(pointer, bucket, ADJACENT_DOTS_VIOLATION)]);
    });

    it.each(BUCKETS_WITH_A_DOT_NEXT_TO_A_HYPHEN_AND_A_RESERVED_AFFIX)('reports the dot next to a hyphen before the reserved affix for $description', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expect(errorsOf(document)).toEqual([bucketErrorAt(pointer, bucket, DOT_NEXT_TO_HYPHEN_VIOLATION)]);
    });

    it.each(ACCEPTED_BUCKETS)('accepts $description', ({ bucket }) => {
        const document = documentWithBucketInTable(index, bucket);

        expectAccepted(document);
    });
});

describe('a bucket name in a bucket root location', () => {
    const pointer = locationPointer(0);

    it.each(BUCKET_ROOTS_THE_FORMER_PATTERN_REJECTED)('rejects $description and names the bucket and the violation at that location', ({ bucket, violation }) => {
        const document = documentWithLocations([`s3://${bucket}/`]);

        expect(errorsOf(document)).toEqual([bucketErrorAt(pointer, bucket, violation)]);
    });

    it.each(BUCKET_ROOTS_THE_FORMER_PATTERN_REJECTED)('reports no pattern error for $description', ({ bucket }) => {
        const document = documentWithLocations([`s3://${bucket}/`]);

        expect(errorsOf(document).filter((error) => error.includes(PATTERN_ERROR))).toEqual([]);
    });

    it.each(BUCKET_ROOTS_REJECTED_BY_BUCKET_RULE)('rejects $description and names the bucket', ({ bucket }) => {
        const document = documentWithLocations([`s3://${bucket}/`]);

        expectErrorAt(document, pointer, bucket);
    });

    it.each(BUCKET_ROOTS_REJECTED_BY_BUCKET_RULE)('blames nothing but that location for $description', ({ bucket }) => {
        const document = documentWithLocations([`s3://${bucket}/`]);

        expect(errorsBlamingAnythingElse(document, pointer)).toEqual([]);
    });

    it.each(BUCKETS_WITH_A_DOT_NEXT_TO_A_HYPHEN)('reports only the dot next to a hyphen violation for $description', ({ bucket }) => {
        const document = documentWithLocations([`s3://${bucket}/`]);

        expect(errorsOf(document)).toEqual([bucketErrorAt(pointer, bucket, DOT_NEXT_TO_HYPHEN_VIOLATION)]);
    });

    it.each(ACCEPTED_BUCKET_ROOTS)('accepts $description', ({ bucket }) => {
        const document = documentWithLocations([`s3://${bucket}/`]);

        expectAccepted(document);
    });
});

describe('bucket names in the locations of several tables', () => {
    it('blames each table with its own bucket', () => {
        const document = documentWithLocations([locationIn('lake-s3alias'), locationIn('xn--lake'), locationIn('abc')]);

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(locationPointer(0), 'lake-s3alias'),
            errorAt(locationPointer(1), 'xn--lake')
        ]));
    });

    it('names the bucket of each table that breaks the bucket rule, whatever the rule', () => {
        const document = documentWithLocations([locationIn('Example-Lake'), locationIn('lake-s3alias'), locationIn('abc')]);

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            bucketErrorAt(locationPointer(0), 'Example-Lake', SHAPE_VIOLATION),
            errorAt(locationPointer(1), 'lake-s3alias')
        ]));
    });

    it('blames only the tables whose buckets have a dot next to a hyphen', () => {
        const document = documentWithLocations([locationIn('my-.bucket'), locationIn('a.b-c'), locationIn('my.-bucket')]);

        const errors = errorsOf(document);

        expect(errors).toEqual([
            bucketErrorAt(locationPointer(0), 'my-.bucket', DOT_NEXT_TO_HYPHEN_VIOLATION),
            bucketErrorAt(locationPointer(2), 'my.-bucket', DOT_NEXT_TO_HYPHEN_VIOLATION)
        ]);
    });

    it('names the bucket of every table beside a schema problem in one of them', () => {
        const document = documentWithTables(
            parquetTable('inventory', locationIn(INVALID_BUCKET)),
            parquetTable('rates', locationIn('example-lake')),
            { ...parquetTable('customers', locationIn('Example-Lake')), format: { type: 'orc' }}
        );

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            bucketErrorAt(locationPointer(0), INVALID_BUCKET, DOT_NEXT_TO_HYPHEN_VIOLATION),
            bucketErrorAt(locationPointer(2), 'Example-Lake', SHAPE_VIOLATION),
            errorAt('/tables/2/format', 'orc')
        ]));
    });

    it('accepts tables whose different buckets each follow the rule', () => {
        const document = documentWithLocations([locationIn('abc'), locationIn('a.b-c'), locationIn('example-lake')]);

        expectAccepted(document);
    });
});

describe('the location pattern of the schema', () => {
    it('describes the shape of an S3 URI and leaves the bucket name to the bucket rule', () => {
        expect(schema.$defs.S3Prefix.pattern).toBe(LOCATION_PATTERN);
    });
});

describe.each(TABLE_POSITIONS)('a location in $table outside the URI shape', ({ index }) => {
    const pointer = locationPointer(index);

    it.each(LOCATIONS_OUTSIDE_THE_URI_SHAPE)('rejects $description with the pattern error alone', ({ location }) => {
        const document = documentWithLocationInTable(index, location);

        expect(errorsOf(document)).toEqual([errorAt(pointer, PATTERN_ERROR)]);
    });

    it.each(LOCATIONS_OUTSIDE_THE_URI_SHAPE)('reports no bucket error for $description', ({ location }) => {
        const document = documentWithLocationInTable(index, location);

        expect(bucketErrorsIn(errorsOf(document))).toEqual([]);
    });
});

describe('the verdict on a location', () => {
    it('is compared with both locations the former rules accepted and locations they rejected', () => {
        const verdicts = new Set(LOCATIONS_COMPARED_WITH_THE_FORMER_RULES.map(wasAcceptedByTheFormerRules));

        expect(verdicts).toEqual(new Set([true, false]));
    });

    it.each(LOCATIONS_COMPARED_WITH_THE_FORMER_RULES)('is the verdict of the former rules for %j', (location) => {
        const { valid } = validator.validate(documentWithLocations([location]));

        expect(valid).toBe(wasAcceptedByTheFormerRules(location));
    });
});

describe.each(TABLE_POSITIONS)('a bucket name in the location of $table beside a schema problem', ({ index }) => {
    const bucketError = bucketErrorAt(locationPointer(index), INVALID_BUCKET, DOT_NEXT_TO_HYPHEN_VIOLATION);

    it.each(SCHEMA_PROBLEMS_BESIDE_A_BUCKET)('is reported beside $description', ({ build }) => {
        const errors = errorsOf(build(index));

        expect(errors).toHaveLength(2);
        expect(errors).toContain(bucketError);
    });
});

describe('a bucket name in a document with a table that is not well-formed', () => {
    const bucketError = bucketErrorAt(locationPointer(0), INVALID_BUCKET, DOT_NEXT_TO_HYPHEN_VIOLATION);
    const wellFormedTable = parquetTable('inventory', locationIn(INVALID_BUCKET));

    it.each(MALFORMED_TABLE_ENTRIES)('reports the bucket of a well-formed table beside $description as a table', ({ value }) => {
        const errors = errorsOf(documentWith('/tables', [wellFormedTable, value]));

        expect(bucketErrorsIn(errors)).toEqual([bucketError]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin('/tables/1')]));
    });

    it.each(MALFORMED_TABLE_ENTRIES)('reports $description as a table without a bucket error', ({ value }) => {
        const errors = errorsOf(documentWith('/tables', [value]));

        expect(bucketErrorsIn(errors)).toEqual([]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin('/tables/0')]));
    });

    it.each(MALFORMED_LOCATIONS)('reports the bucket of a well-formed table beside $description as a location', ({ value }) => {
        const malformedTable = { ...parquetTable('rates', locationIn('example-lake')), location: value };

        const errors = errorsOf(documentWith('/tables', [wellFormedTable, malformedTable]));

        expect(bucketErrorsIn(errors)).toEqual([bucketError]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin(locationPointer(1))]));
    });

    it.each(MALFORMED_LOCATIONS)('reports $description as a location without a bucket error', ({ value }) => {
        const malformedTable = { ...parquetTable('rates', locationIn('example-lake')), location: value };

        const errors = errorsOf(documentWith('/tables', [malformedTable]));

        expect(bucketErrorsIn(errors)).toEqual([]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin(locationPointer(0))]));
    });

    it('reports the bucket of a well-formed table beside a table without a location', () => {
        const tableWithoutLocation: JsonObject = { name: 'rates', format: { type: 'parquet' }};

        const errors = errorsOf(documentWith('/tables', [wellFormedTable, tableWithoutLocation]));

        expect(bucketErrorsIn(errors)).toEqual([bucketError]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin('/tables/1')]));
    });

    it('reports a table without a location without a bucket error', () => {
        const tableWithoutLocation: JsonObject = { name: 'rates', format: { type: 'parquet' }};

        const errors = errorsOf(documentWith('/tables', [tableWithoutLocation]));

        expect(bucketErrorsIn(errors)).toEqual([]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin('/tables/0')]));
    });

    it.each(MALFORMED_TABLE_LISTS)('reports $description as the table list without a bucket error', ({ value }) => {
        const errors = errorsOf(documentWith('/tables', value));

        expect(bucketErrorsIn(errors)).toEqual([]);
        expect(errors).toEqual(expect.arrayContaining([errorWithin('/tables')]));
    });

    it('reports a missing table list without a bucket error', () => {
        const errors = errorsOf(documentWithout('/tables'));

        expect(bucketErrorsIn(errors)).toEqual([]);
    });
});

describe('a bucket name in a document the guards reject', () => {
    it('is left out when the document is nested too deeply', () => {
        const document = { ...documentWithBucketInTable(0, INVALID_BUCKET), notes: nestedArrays(MAX_NESTING_DEPTH + 2) };

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });

    it('is left out when the document holds a value that is not plain JSON', () => {
        const document = { ...documentWithBucketInTable(0, INVALID_BUCKET), notes: new Date(0) };

        expect(errorsOf(document)).toEqual([NOT_PLAIN_JSON_ERROR]);
    });
});

describe('table locations whose bucket breaks the bucket rule', () => {
    const badBucketErrorAt = (index: number): string => bucketErrorAt(locationPointer(index), BAD_BUCKET, SHAPE_VIOLATION);

    it.each(OVERLAPPING_LOCATIONS_IN_A_BAD_BUCKET)('report the bucket errors alone for $description', ({ locations }) => {
        const document = documentWithLocations(locations);

        expect(errorsOf(document)).toEqual([badBucketErrorAt(0), badBucketErrorAt(1)]);
    });

    it.each(OVERLAPPING_GOOD_PAIR_AMONG_BAD_LOCATIONS)('report the overlap of a good pair once when it comes $description', ({ locations, badBucketIndexes, earlierGoodIndex, laterGoodIndex }) => {
        const document = documentWithLocations(locations);

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            ...badBucketIndexes.map(badBucketErrorAt),
            errorAt(locationPointer(laterGoodIndex), 'overlaps', locationPointer(earlierGoodIndex))
        ]));
    });

    it('still report a duplicate table name beside the bucket errors', () => {
        const document = documentWithTables(
            parquetTable('inventory', BAD_BUCKET_ROOT),
            parquetTable('inventory', BAD_BUCKET_PREFIX)
        );

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            badBucketErrorAt(0),
            badBucketErrorAt(1),
            errorAt('/tables/1/name', 'duplicate', 'inventory')
        ]));
    });
});
