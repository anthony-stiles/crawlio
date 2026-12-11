import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { Compatibility, CompatibilityReader, ConfigValidator, CrawlioConfig } from '../src';
import { expectAccepted } from './support/ValidationExpectations';

const FULL_EXAMPLE = 'crawlio.config.json';
const MINIMAL_EXAMPLE = 'minimal.config.json';
const EXAMPLES_DIRECTORY = join(__dirname, '..', '..', '..', 'examples');
const SYNTHETIC_BUCKET = 'example-lake';
const ACCOUNT_ID_LIKE = /\d{12}/;
const BUCKET_IN_LOCATION = /s3:\/\/([^/"]+)\//g;

function readExampleText(fileName: string): string {
    return readFileSync(join(EXAMPLES_DIRECTORY, fileName), 'utf8');
}

function readExample(fileName: string): unknown {
    return JSON.parse(readExampleText(fileName));
}

function bucketsNamedIn(fileName: string): string[] {
    return [...readExampleText(fileName).matchAll(BUCKET_IN_LOCATION)].map((match) => match[1]);
}

function overlappingPairsOf(locations: readonly string[]): string[][] {
    return locations.flatMap((first, index) => locations
        .slice(index + 1)
        .filter((second) => first.startsWith(second) || second.startsWith(first))
        .map((second) => [first, second]));
}

function readersOf(compatibility: Compatibility | undefined): readonly CompatibilityReader[] {
    return compatibility?.readers ?? [];
}

function validConfigOf(fileName: string): CrawlioConfig {
    const result = new ConfigValidator().validate(readExample(fileName));
    if (!result.valid) {
        throw new Error(`${fileName} is invalid: ${result.errors.join('; ')}`);
    }

    return result.config;
}

describe('shipped examples', () => {
    it.each([FULL_EXAMPLE, MINIMAL_EXAMPLE])('%s is valid and returned unchanged', (fileName) => {
        expectAccepted(readExample(fileName));
    });

    it.each([FULL_EXAMPLE, MINIMAL_EXAMPLE])('%s names only the synthetic example-lake bucket', (fileName) => {
        const buckets = bucketsNamedIn(fileName);

        expect(buckets.length).toBeGreaterThan(0);
        expect(buckets.filter((bucket) => bucket !== SYNTHETIC_BUCKET)).toEqual([]);
    });

    it.each([FULL_EXAMPLE, MINIMAL_EXAMPLE])('%s contains no number that looks like an AWS account id', (fileName) => {
        const text = readExampleText(fileName);

        expect(text).not.toMatch(ACCOUNT_ID_LIKE);
    });

    it.each([FULL_EXAMPLE, MINIMAL_EXAMPLE])('%s does not use the removed locked preset', (fileName) => {
        const text = readExampleText(fileName);

        expect(text).not.toContain('"locked"');
    });
});

describe('examples/crawlio.config.json', () => {
    it('gives every table a location that neither equals nor contains another', () => {
        const locations = validConfigOf(FULL_EXAMPLE).tables.map((table) => table.location);

        expect(overlappingPairsOf(locations)).toEqual([]);
    });

    it('belongs to the example-prod deployment', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.deployment).toBe('example-prod');
    });

    it('lists the inventory, rates and customers tables in that order', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.tables.map((table) => table.name)).toEqual(['inventory', 'rates', 'customers']);
    });

    it('reads the tables as parquet, csv and json', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.tables.map((table) => table.format.type)).toEqual(['parquet', 'csv', 'json']);
    });

    it('places every table under the example-lake bucket', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.tables.map((table) => table.location)).toEqual([
            's3://example-lake/lake/inventory/',
            's3://example-lake/lake/rates/',
            's3://example-lake/lake/customers/'
        ]);
    });

    it('declares the rates columns', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.tables[1].columns).toEqual([
            { name: 'comp_cd', type: 'string' },
            { name: 'rate', type: 'double' }
        ]);
    });

    it('reads customers as gzip json with the additive preset and a tmp exclusion', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.tables[2]).toMatchObject({
            format: { type: 'json', compression: 'gzip' },
            evolution: { preset: 'additive' },
            exclude: ['**/*.tmp']
        });
    });

    it('sets the defaults every table inherits', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.defaults).toMatchObject({
            database: 'example_lake',
            mode: 'active',
            partitionIndex: { name: 'crawler_partition_index' },
            evolution: { preset: 'auto', overrides: {}, bootstrap: false },
            inspection: { parquetTailBytes: 65536, textHeadBytes: 65536, exactCountMaxBytes: 8388608 },
            removalGraceSeconds: 1800
        });
    });

    it('declares the readers of the lake in the defaults', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(readersOf(config.defaults.compatibility)).not.toEqual([]);
    });

    it('overrides the default readers in at least one table', () => {
        const config = validConfigOf(FULL_EXAMPLE);
        const defaultReaders = readersOf(config.defaults.compatibility);

        const overridingReaders = config.tables
            .map((table) => readersOf(table.compatibility))
            .filter((readers) => readers.length > 0 && !isDeepStrictEqual(readers, defaultReaders));

        expect(overridingReaders).not.toEqual([]);
    });

    it('looks back 72 hours when reconciling', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.defaults.reconcile?.lookbackHours).toBe(72);
    });

    it('partitions by arrival year, month, day and hour', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.defaults.partitionKeys?.map((key) => key.name)).toEqual(['arrivalyear', 'arrivalmonth', 'arrivalday', 'arrivalhour']);
    });

    it('delivers to a log sink and an eventbridge sink', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.sinks?.map((sink) => sink.type)).toEqual(['log', 'eventbridge']);
    });

    it('sends active partition and schema events from both origins to the crawlio-events bus', () => {
        const config = validConfigOf(FULL_EXAMPLE);

        expect(config.sinks?.[1]).toStrictEqual({
            type: 'eventbridge',
            busName: 'crawlio-events',
            filter: {
                events: ['PartitionAvailable', 'SchemaChanged', 'SchemaQuarantined'],
                origins: ['notification', 'reconcile'],
                modes: ['active']
            }
        });
    });
});

describe('examples/minimal.config.json', () => {
    it('holds only the required top-level properties', () => {
        const config = validConfigOf(MINIMAL_EXAMPLE);

        expect(Object.keys(config).sort()).toEqual(['defaults', 'deployment', 'tables', 'version']);
    });

    it('declares no sinks', () => {
        const config = validConfigOf(MINIMAL_EXAMPLE);

        expect(config.sinks).toBeUndefined();
    });

    it('sets only the default database', () => {
        const config = validConfigOf(MINIMAL_EXAMPLE);

        expect(config.defaults).toStrictEqual({ database: expect.any(String) });
    });

    it('defines exactly one parquet table with only required properties', () => {
        const config = validConfigOf(MINIMAL_EXAMPLE);

        expect(config.tables).toStrictEqual([
            {
                name: expect.any(String),
                location: expect.stringMatching(/^s3:\/\//),
                format: { type: 'parquet' }
            }
        ]);
    });
});
