import { Stack } from 'aws-cdk-lib';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { Crawlio, CrawlioState } from '../lib';
import { GLUE_DENIED_ACTIONS } from './support/CrawlioContract';
import { AttemptedFixture } from './support/AttemptedFixture';
import { permissionsOfCrawlio } from './support/CrawlioFunctionRoles';
import {
    ARCHIVE_BUCKET_NAME,
    CrawlioFixture,
    FixtureOverrides,
    createFixture,
    createFixtureWithState
} from './support/CrawlioFixture';
import { CRAWLIO_FUNCTIONS, CrawlioFunctionSpec } from './support/CrawlioFunctions';
import {
    bucketLocations,
    catalogDatabases,
    distinctNames,
    importEventBuses,
    importKeys,
    repeated,
    tablePrefixes
} from './support/EdgeCaseProps';
import { patternsMatching } from './support/IamPattern';
import { PolicyStatement, PolicyStatements } from './support/PolicyStatements';
import { RolePermissions } from './support/RolePermissions';
import { prefixesWithWildcardForms } from './support/BucketListings';
import { resourceCountsOf, statementShapesOf } from './support/StatementShapes';
import { sortedUnique } from './support/TemplateJson';

interface HostileResource {
    readonly label: string;
    readonly create: () => CrawlioFixture;
    readonly literalResource: string;
    readonly widerResource: string;
}

interface HostileListing {
    readonly label: string;
    readonly prefix: string;
    readonly literalListing: string;
    readonly widerListing: string;
}

interface RepeatedEntry {
    readonly label: string;
    readonly listedOnce: FixtureOverrides;
    readonly listedRepeatedly: FixtureOverrides;
}

type CountsPerBoundary = readonly (readonly [number, number[]])[];

const EDGE_LAKE = 'edge-lake';
const EDGE_CONFIG = 'edge-config';
const PARTITION = 'arn:{{Ref:AWS::Partition}}';
const GLUE_ARN = `${PARTITION}:glue:{{Ref:AWS::Region}}:{{Ref:AWS::AccountId}}`;
const TWICE = 2;
const MANY_TIMES = 6;
const NON_LIST_TABLES = CRAWLIO_FUNCTIONS.filter(({ name }) => name !== 'list_tables');
const DATA_PROCESSING = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'ingest' || name === 'apply_partition');
const LISTING_AND_PROCESSING = CRAWLIO_FUNCTIONS.filter(({ name }) => name !== 'list_tables');
const ALLOWED_CONTROL_CODES = [0x09, 0x0a, 0x0d];
const LATIN_1_RANGE = [0x20, 0xff];

const DATABASE_COUNTS = [1, 5, 6, 10, 11];
const TABLES_PER_DATABASE = 2;
const OBJECT_STATEMENT_SIZES: CountsPerBoundary = [
    [9, [9]],
    [10, [10]],
    [11, [1, 10]],
    [20, [10, 10]],
    [21, [1, 10, 10]]
];
const LISTED_PREFIX_COUNTS = [9, 10, 11, 20, 21];
const BUCKET_STATEMENT_SIZES: CountsPerBoundary = [
    [9, [9]],
    [10, [10]],
    [11, [1, 10]]
];
const KEY_AND_BUS_STATEMENT_SIZES: CountsPerBoundary = [
    [0, []],
    [1, [1]],
    [10, [10]],
    [11, [1, 10]]
];

function importLake(stack: Stack): IBucket {
    return Bucket.fromBucketName(stack, 'EdgeLake', EDGE_LAKE);
}

function lakePrefixes(prefixes: readonly string[]): FixtureOverrides {
    return (stack) => ({ dataLocations: [{ bucket: importLake(stack), prefixes }]});
}

function lakeOnlyIn(statement: PolicyStatement): boolean {
    return statement.resources.every((resource) => resource.includes(`:::${EDGE_LAKE}`));
}

function edgeBucketOnly(statement: PolicyStatement): boolean {
    return statement.resources.every((resource) => resource.includes(':::edge-bucket-'));
}

function permissionsOf(fixture: CrawlioFixture, { handler }: CrawlioFunctionSpec): RolePermissions {
    return fixture.resources.permissionsOfFunction(handler);
}

function byFunction<T>(specs: readonly CrawlioFunctionSpec[], valueOf: (spec: CrawlioFunctionSpec) => T): Record<string, T> {
    return Object.fromEntries(specs.map((spec) => [spec.name, valueOf(spec)]));
}

function resourceCountsByFunction(
    fixture: CrawlioFixture,
    specs: readonly CrawlioFunctionSpec[],
    select: (allowed: PolicyStatements) => PolicyStatements
): Record<string, number[]> {
    return byFunction(specs, (spec) => resourceCountsOf(select(permissionsOf(fixture, spec).allowed)));
}

function shapesByFunction(fixture: CrawlioFixture): Record<string, ReturnType<typeof statementShapesOf>> {
    return byFunction(CRAWLIO_FUNCTIONS, (spec) => statementShapesOf(permissionsOf(fixture, spec).allowed));
}

function grantsByFunction(fixture: CrawlioFixture): Record<string, Record<string, string[]>> {
    return byFunction(CRAWLIO_FUNCTIONS, (spec) => permissionsOf(fixture, spec).allowed.resourcesByAction);
}

function expectedGrantsByFunction(fixture: CrawlioFixture): Record<string, Record<string, string[]>> {
    return byFunction(CRAWLIO_FUNCTIONS, ({ name }) => fixture.grantsOf().allowedFor(name));
}

function everyWhere<T>(specs: readonly CrawlioFunctionSpec[], value: T): Record<string, T> {
    return byFunction(specs, () => value);
}

function isPolicyCharacter(character: string): boolean {
    const code = character.codePointAt(0) ?? 0;
    const [lowest, highest] = LATIN_1_RANGE;

    return ALLOWED_CONTROL_CODES.includes(code) || (code >= lowest && code <= highest);
}

function containsRejectedCharacter(text: string): boolean {
    return ![...text].every(isPolicyCharacter);
}

function withDataPrefix(prefix: string): CrawlioFixture {
    return createFixture(lakePrefixes([prefix]));
}

function withDatabase(name: string): CrawlioFixture {
    return createFixture({ catalog: { databases: [{ name, tables: ['example_table']}]}});
}

function withTable(table: string): CrawlioFixture {
    return createFixture({ catalog: { databases: [{ name: 'example_lake', tables: [table]}]}});
}

function withConfigKey(key: string): CrawlioFixture {
    return createFixture((stack) => ({ config: { bucket: Bucket.fromBucketName(stack, 'EdgeConfig', EDGE_CONFIG), key }}));
}

function withArchivePrefix(archivePrefix: string): CrawlioFixture {
    return createFixtureWithState((stack) =>
        new CrawlioState(stack, 'State', { archiveBucket: Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME), archivePrefix })
    );
}

const HOSTILE_RESOURCES: readonly HostileResource[] = [
    {
        label: 'a plain data prefix',
        create: () => withDataPrefix('lake/plain/'),
        literalResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/plain/object`,
        widerResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/other/object`
    },
    {
        label: 'a data prefix containing *',
        create: () => withDataPrefix('lake/b*/'),
        literalResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/b*/object`,
        widerResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/bXYZ/object`
    },
    {
        label: 'a data prefix containing ?',
        create: () => withDataPrefix('lake/c?/'),
        literalResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/c?/object`,
        widerResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/cX/object`
    },
    {
        label: 'a data prefix containing a policy variable',
        create: () => withDataPrefix('lake/d${aws:username}/'),
        literalResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/d` + '${aws:username}/object',
        widerResource: `${PARTITION}:s3:::${EDGE_LAKE}/lake/dalice/object`
    },
    {
        label: 'a database named *',
        create: () => withDatabase('*'),
        literalResource: `${GLUE_ARN}:database/*`,
        widerResource: `${GLUE_ARN}:database/other_database`
    },
    {
        label: 'a database name ending in *',
        create: () => withDatabase('lake_*'),
        literalResource: `${GLUE_ARN}:database/lake_*`,
        widerResource: `${GLUE_ARN}:database/lake_other`
    },
    {
        label: 'a table named *',
        create: () => withTable('*'),
        literalResource: `${GLUE_ARN}:table/example_lake/*`,
        widerResource: `${GLUE_ARN}:table/example_lake/other_table`
    },
    {
        label: 'a table name ending in *',
        create: () => withTable('inventory_*'),
        literalResource: `${GLUE_ARN}:table/example_lake/inventory_*`,
        widerResource: `${GLUE_ARN}:table/example_lake/inventory_other`
    },
    {
        label: 'a table name containing ?',
        create: () => withTable('inventory_?'),
        literalResource: `${GLUE_ARN}:table/example_lake/inventory_?`,
        widerResource: `${GLUE_ARN}:table/example_lake/inventory_x`
    },
    {
        label: 'a config key containing *',
        create: () => withConfigKey('cfg*.json'),
        literalResource: `${PARTITION}:s3:::${EDGE_CONFIG}/cfg*.json`,
        widerResource: `${PARTITION}:s3:::${EDGE_CONFIG}/cfg-other.json`
    },
    {
        label: 'an archive prefix containing *',
        create: () => withArchivePrefix('a*/'),
        literalResource: `${PARTITION}:s3:::${ARCHIVE_BUCKET_NAME}/a*/object`,
        widerResource: `${PARTITION}:s3:::${ARCHIVE_BUCKET_NAME}/abc/object`
    }
];

const HOSTILE_LISTINGS: readonly HostileListing[] = [
    { label: 'a data prefix containing *', prefix: 'lake/b*/', literalListing: 'lake/b*/', widerListing: 'lake/bXYZ/' },
    { label: 'a data prefix containing ?', prefix: 'lake/c?/', literalListing: 'lake/c?/', widerListing: 'lake/cX/' },
    {
        label: 'a data prefix containing a policy variable',
        prefix: 'lake/d${aws:username}/',
        literalListing: 'lake/d${aws:username}/',
        widerListing: 'lake/dalice/'
    }
];

const NON_LATIN_1_VALUES: readonly (readonly [string, () => CrawlioFixture])[] = [
    ['a Japanese data prefix', () => withDataPrefix('lake/日本語/')],
    ['a Japanese archive prefix', () => withArchivePrefix('日本語/')]
];

const REPEATED_ENTRIES: readonly RepeatedEntry[] = [
    {
        label: 'a data prefix',
        listedOnce: lakePrefixes(tablePrefixes(3)),
        listedRepeatedly: lakePrefixes(repeated(tablePrefixes(3), MANY_TIMES))
    },
    {
        label: 'a data location',
        listedOnce: lakePrefixes(tablePrefixes(7)),
        listedRepeatedly: (stack) => {
            const bucket = importLake(stack);

            return { dataLocations: repeated([{ bucket, prefixes: tablePrefixes(7) }], TWICE) };
        }
    },
    {
        label: 'an event bus',
        listedOnce: (stack) => ({ eventBuses: importEventBuses(stack, 'Edge', distinctNames(11, 'bus')) }),
        listedRepeatedly: (stack) => ({ eventBuses: importEventBuses(stack, 'Edge', repeated(distinctNames(11, 'bus'), TWICE)) })
    },
    {
        label: 'an encryption key',
        listedOnce: (stack) => ({ dataEncryptionKeys: importKeys(stack, 'Edge', distinctNames(11, 'key')) }),
        listedRepeatedly: (stack) => ({ dataEncryptionKeys: importKeys(stack, 'Edge', repeated(distinctNames(11, 'key'), TWICE)) })
    }
];

function createTwoDistinctCrawlios(): { fixture: CrawlioFixture; crawlios: Crawlio[] } {
    const fixture = createFixture((stack) => ({
        catalog: { databases: [{ name: 'first_database', tables: ['first_table']}]},
        dataLocations: [{ bucket: Bucket.fromBucketName(stack, 'FirstLake', 'first-lake'), prefixes: ['first/']}],
        eventBuses: importEventBuses(stack, 'First', ['first-bus']),
        dataEncryptionKeys: importKeys(stack, 'First', ['first-key'])
    }));
    const second = fixture.addCrawlio('Second', (stack) => ({
        config: { bucket: fixture.configBucket, key: 'second/config.json' },
        catalog: { databases: [{ name: 'second_database', tables: ['second_table', 'second_other_table']}, { name: 'second_shadow', exclusive: true }]},
        dataLocations: [{ bucket: Bucket.fromBucketName(stack, 'SecondLake', 'second-lake'), prefixes: ['second/a/', 'second/b/']}],
        eventBuses: importEventBuses(stack, 'Second', ['second-bus']),
        dataEncryptionKeys: importKeys(stack, 'Second', ['second-key'])
    }));

    return { fixture, crawlios: [fixture.crawlio, second]};
}

function createFullyWiredFixture(): CrawlioFixture {
    const fixture = createFixture((stack) => ({
        eventBuses: importEventBuses(stack, 'Wired', ['wired-bus']),
        dataEncryptionKeys: importKeys(stack, 'Wired', ['wired-key'])
    }));
    fixture.crawlio.receiveFrom(fixture.lakeBucket, 'lake/');

    return fixture;
}

describe('Crawlio permissions edge cases', () => {
    describe('glue statements', () => {
        it.each(DATABASE_COUNTS)('lists each of %i databases and its tables once', (databaseCount) => {
            const fixture = createFixture({ catalog: { databases: catalogDatabases(databaseCount, TABLES_PER_DATABASE) }});

            const glueResources = permissionsOf(fixture, NON_LIST_TABLES[0]).allowed.granting('glue:GetTable').all.flatMap((s) => s.resources);

            expect(glueResources).toHaveLength(1 + databaseCount * (1 + TABLES_PER_DATABASE));
            expect(new Set(glueResources).size).toBe(glueResources.length);
        });
    });

    describe('statement chunking at the boundaries', () => {
        it.each(OBJECT_STATEMENT_SIZES)('splits %i prefixes of one bucket into object statements of %j resources', (prefixCount, sizes) => {
            const fixture = createFixture(lakePrefixes(tablePrefixes(prefixCount)));

            const counts = resourceCountsByFunction(fixture, DATA_PROCESSING, (allowed) => allowed.granting('s3:GetObject').where(lakeOnlyIn));

            expect(counts).toEqual(everyWhere(DATA_PROCESSING, sizes));
        });

        it.each(OBJECT_STATEMENT_SIZES)('grants version reads on the same resources as object reads for %i prefixes of one bucket', (prefixCount) => {
            const fixture = createFixture(lakePrefixes(tablePrefixes(prefixCount)));

            const versionReads = byFunction(DATA_PROCESSING, (spec) =>
                permissionsOf(fixture, spec).allowed.granting('s3:GetObjectVersion').where(lakeOnlyIn).resources
            );
            const objectReads = byFunction(DATA_PROCESSING, (spec) =>
                permissionsOf(fixture, spec).allowed.granting('s3:GetObject').where(lakeOnlyIn).resources
            );

            expect(objectReads[DATA_PROCESSING[0].name]).toHaveLength(prefixCount);
            expect(versionReads).toEqual(objectReads);
        });

        it.each(LISTED_PREFIX_COUNTS)('lists every one of %i prefixes of one bucket together with its wildcard form', (prefixCount) => {
            const prefixes = tablePrefixes(prefixCount);
            const fixture = createFixture(lakePrefixes(prefixes));

            const listed = byFunction(LISTING_AND_PROCESSING, (spec) =>
                sortedUnique(
                    permissionsOf(fixture, spec)
                        .allowed.granting('s3:ListBucket')
                        .where(lakeOnlyIn)
                        .all.flatMap((statement) => statement.conditionValues('StringLike', 's3:prefix'))
                )
            );

            expect(listed).toEqual(everyWhere(LISTING_AND_PROCESSING, prefixesWithWildcardForms(prefixes)));
        });

        it.each(BUCKET_STATEMENT_SIZES)('splits the objects of %i buckets into statements of %j resources', (bucketCount, sizes) => {
            const fixture = createFixture((stack) => ({ dataLocations: bucketLocations(stack, bucketCount, 1) }));

            const counts = resourceCountsByFunction(fixture, DATA_PROCESSING, (allowed) =>
                allowed.granting('s3:GetObject').where(edgeBucketOnly)
            );

            expect(counts).toEqual(everyWhere(DATA_PROCESSING, sizes));
        });

        it.each(BUCKET_STATEMENT_SIZES)('lists each of %i buckets in a statement of its own', (bucketCount) => {
            const fixture = createFixture((stack) => ({ dataLocations: bucketLocations(stack, bucketCount, 1) }));

            const counts = resourceCountsByFunction(fixture, LISTING_AND_PROCESSING, (allowed) =>
                allowed.granting('s3:ListBucket').where(edgeBucketOnly)
            );

            expect(counts).toEqual(everyWhere(LISTING_AND_PROCESSING, repeated([1], bucketCount)));
        });

        it.each(KEY_AND_BUS_STATEMENT_SIZES)('splits %i keys and event buses into statements of %j resources', (count, sizes) => {
            const fixture = createFixture((stack) => ({
                dataEncryptionKeys: importKeys(stack, 'Edge', distinctNames(count, 'key')),
                eventBuses: importEventBuses(stack, 'Edge', distinctNames(count, 'bus'))
            }));

            const decryption = resourceCountsByFunction(fixture, DATA_PROCESSING, (allowed) => allowed.servicing('kms'));
            const publishing = resourceCountsByFunction(fixture, DATA_PROCESSING, (allowed) => allowed.servicing('events'));

            expect(decryption).toEqual(everyWhere(DATA_PROCESSING, sizes));
            expect(publishing).toEqual(everyWhere(DATA_PROCESSING, sizes));
        });
    });

    describe.each(REPEATED_ENTRIES)('configuring $label repeatedly', ({ listedOnce, listedRepeatedly }) => {
        it('grants exactly what listing it once grants', () => {
            const fixture = createFixture(listedRepeatedly);

            expect(grantsByFunction(fixture)).toEqual(expectedGrantsByFunction(fixture));
        });

        it('creates the same statements as listing it once', () => {
            const once = createFixture(listedOnce);
            const repeatedly = createFixture(listedRepeatedly);

            expect(shapesByFunction(repeatedly)).toEqual(shapesByFunction(once));
        });
    });

    describe('one bucket in two data locations', () => {
        const SPLIT_LOCATIONS: FixtureOverrides = (stack) => {
            const bucket = importLake(stack);

            return {
                dataLocations: [
                    { bucket, prefixes: ['lake/first/']},
                    { bucket, prefixes: ['lake/second/']}
                ]
            };
        };

        it.each(LISTING_AND_PROCESSING)('lets the $name function list the prefixes of both locations', (spec) => {
            const fixture = createFixture(SPLIT_LOCATIONS);

            const listing = permissionsOf(fixture, spec).allowed.granting('s3:ListBucket').where(lakeOnlyIn);

            expect(listing.all.flatMap((statement) => statement.conditionValues('StringLike', 's3:prefix')).sort()).toEqual([
                'lake/first/',
                'lake/first/*',
                'lake/second/',
                'lake/second/*'
            ]);
        });

        it.each(DATA_PROCESSING)('lets the $name function read the objects of both locations', (spec) => {
            const fixture = createFixture(SPLIT_LOCATIONS);

            const reading = permissionsOf(fixture, spec).allowed.granting('s3:GetObject').where(lakeOnlyIn);

            expect(reading.resources).toEqual([
                `${PARTITION}:s3:::${EDGE_LAKE}/lake/first/*`,
                `${PARTITION}:s3:::${EDGE_LAKE}/lake/second/*`
            ]);
        });

        it.each(DATA_PROCESSING)('lets the $name function read the object versions of both locations', (spec) => {
            const fixture = createFixture(SPLIT_LOCATIONS);

            const versionReading = permissionsOf(fixture, spec).allowed.granting('s3:GetObjectVersion').where(lakeOnlyIn);

            expect(versionReading.resources).toEqual([
                `${PARTITION}:s3:::${EDGE_LAKE}/lake/first/*`,
                `${PARTITION}:s3:::${EDGE_LAKE}/lake/second/*`
            ]);
        });

        it.each(LISTING_AND_PROCESSING)('lists the bucket for the $name function in a single statement', (spec) => {
            const fixture = createFixture(SPLIT_LOCATIONS);

            const listing = permissionsOf(fixture, spec).allowed.granting('s3:ListBucket').where(lakeOnlyIn);

            expect(listing.size).toBe(1);
        });
    });

    describe('prefixes that overlap or lack a trailing slash', () => {
        it.each([
            ['nested prefixes', ['lake/', 'lake/inventory/']],
            ['a prefix without a trailing slash', ['lake/inv']]
        ])('grants every prefix of %s as written', (_label, prefixes) => {
            const fixture = createFixture(lakePrefixes(prefixes));

            const reading = permissionsOf(fixture, DATA_PROCESSING[0]).allowed.granting('s3:GetObject').where(lakeOnlyIn);
            const versionReading = permissionsOf(fixture, DATA_PROCESSING[0]).allowed.granting('s3:GetObjectVersion').where(lakeOnlyIn);
            const listing = permissionsOf(fixture, DATA_PROCESSING[0]).allowed.granting('s3:ListBucket').where(lakeOnlyIn);

            expect(reading.resources).toEqual(prefixes.map((prefix) => `${PARTITION}:s3:::${EDGE_LAKE}/${prefix}*`).sort());
            expect(versionReading.resources).toEqual(reading.resources);
            expect(listing.all.flatMap((statement) => statement.conditionValues('StringLike', 's3:prefix')).sort()).toEqual(
                prefixesWithWildcardForms(prefixes)
            );
        });
    });

    describe('values that IAM would read as patterns', () => {
        describe.each(HOSTILE_RESOURCES)('with $label', ({ create, literalResource, widerResource }) => {
            it('never grants more than the literal text', () => {
                const attempt = AttemptedFixture.of(create);

                expect(patternsMatching(attempt.grantedResources, widerResource)).toEqual([]);
            });

            it('grants the literal text unless it rejects the value', () => {
                const attempt = AttemptedFixture.of(create);

                const grantsLiteralText = patternsMatching(attempt.grantedResources, literalResource).length > 0;

                expect(attempt.rejected || grantsLiteralText).toBe(true);
            });
        });

        it('accepts and grants a plain data prefix', () => {
            const attempt = AttemptedFixture.of(() => withDataPrefix('lake/plain/'));

            expect(attempt.rejected).toBe(false);
            expect(patternsMatching(attempt.grantedResources, `${PARTITION}:s3:::${EDGE_LAKE}/lake/plain/object`)).not.toEqual([]);
        });

        describe.each(HOSTILE_LISTINGS)('listing $label', ({ prefix, literalListing, widerListing }) => {
            it('never lists more than the literal prefix', () => {
                const attempt = AttemptedFixture.of(() => withDataPrefix(prefix));

                expect(patternsMatching(attempt.grantedListingPatterns, widerListing)).toEqual([]);
            });

            it('lists the literal prefix unless it rejects the value', () => {
                const attempt = AttemptedFixture.of(() => withDataPrefix(prefix));

                const listsLiteralPrefix = patternsMatching(attempt.grantedListingPatterns, literalListing).length > 0;

                expect(attempt.rejected || listsLiteralPrefix).toBe(true);
            });
        });
    });

    describe('characters IAM policy documents cannot carry', () => {
        it.each(NON_LATIN_1_VALUES)('never puts %s into a policy', (_label, create) => {
            const attempt = AttemptedFixture.of(create);

            expect(attempt.everyGrantedString.filter(containsRejectedCharacter)).toEqual([]);
        });

        it('keeps a Latin-1 data prefix in the policy', () => {
            const attempt = AttemptedFixture.of(() => withDataPrefix('lake/données/'));

            expect(attempt.rejected).toBe(false);
            expect(patternsMatching(attempt.grantedResources, `${PARTITION}:s3:::${EDGE_LAKE}/lake/données/object`)).not.toEqual([]);
        });
    });

    describe('empty optional lists', () => {
        it('creates no encryption or publishing statements', () => {
            const fixture = createFixture({ dataEncryptionKeys: [], eventBuses: []});

            const grants = CRAWLIO_FUNCTIONS.flatMap((spec) => permissionsOf(fixture, spec).allowed.all);

            expect(new PolicyStatements(grants).servicing('kms').size + new PolicyStatements(grants).servicing('events').size).toBe(0);
        });

        it('leaves no role with a statement that has no actions or no resources', () => {
            const fixture = createFixture({ dataEncryptionKeys: [], eventBuses: []});

            const hollow = fixture.resources
                .ofType('AWS::IAM::Role')
                .flatMap((role) => fixture.resources.permissionsOf(role).statements.all)
                .filter((statement) => statement.actions.length === 0 || statement.resources.length === 0);

            expect(hollow).toEqual([]);
        });
    });

    describe('denying glue deletion', () => {
        it('denies it on every role that can use glue', () => {
            const fixture = createFullyWiredFixture();

            const gluePermissions = fixture.resources
                .ofType('AWS::IAM::Role')
                .map((role) => fixture.resources.permissionsOf(role))
                .filter((permissions) => permissions.allowed.servicing('glue').size > 0);
            const withoutDeny = gluePermissions.filter(
                (permissions) =>
                    !permissions.denied.all.some(
                        (statement) => statement.resources.includes('*') && GLUE_DENIED_ACTIONS.every((action) => statement.actions.includes(action))
                    )
            );

            expect(gluePermissions).toHaveLength(NON_LIST_TABLES.length);
            expect(withoutDeny.map(({ role }) => role.logicalId)).toEqual([]);
        });
    });

    describe('two crawlios in one stack', () => {
        it.each(CRAWLIO_FUNCTIONS)('gives the $name function of each crawlio only the grants of its own configuration', (spec) => {
            const { fixture, crawlios } = createTwoDistinctCrawlios();

            const granted = crawlios.map((crawlio) => permissionsOfCrawlio(fixture, crawlio, spec).allowed.resourcesByAction);

            expect(granted).toEqual(crawlios.map((crawlio) => fixture.grantsOf(crawlio).allowedFor(spec.name)));
        });
    });
});
