import { CrawlioCatalogDatabase } from '../lib';
import { createFixture } from './support/CrawlioFixture';
import { messageThrownBy } from './support/ThrownMessage';

const LISTED_DATABASE = 'example_shared';
const OTHER_DATABASE = 'example_other';
const MAXIMUM_NAME_LENGTH = 255;

const NAMES_OUTSIDE_THE_GLUE_NAME_PATTERN: readonly (readonly [string, string])[] = [
    ['an uppercase letter', 'Example_Lake'],
    ['a hyphen', 'example-lake'],
    ['a space', 'example lake'],
    ['a dot', 'example.lake'],
    ['a slash', 'example/lake'],
    ['a letter outside ASCII', 'example_lak\u00e8']
];

const NAMES_INSIDE_THE_GLUE_NAME_PATTERN: readonly (readonly [string, string])[] = [
    ['a single letter', 'a'],
    ['a single digit', '0'],
    ['an underscore', '_'],
    ['letters, digits and an underscore', 'example_lake_2'],
    ['255 characters', 'a'.repeat(MAXIMUM_NAME_LENGTH)]
];

const PATTERN_CHARACTER_NAMES: readonly (readonly [string, string])[] = [
    ['a question mark', 'lake_?'],
    ['a dollar sign', 'lake$'],
    ['a policy variable', 'lake_${aws:username}']
];

const DATABASES_WITHOUT_TABLES: readonly (readonly [string, CrawlioCatalogDatabase])[] = [
    ['omits the tables', { name: LISTED_DATABASE }],
    ['lists an empty list of tables', { name: LISTED_DATABASE, tables: []}],
    ['says it is not exclusive without listing tables', { name: LISTED_DATABASE, exclusive: false }]
];

const TABLES_OF_AN_EXCLUSIVE_DATABASE: readonly (readonly [string, readonly string[]])[] = [
    ['one table', ['inventory']],
    ['several tables', ['inventory', 'rates']]
];

function createWith(databases: readonly CrawlioCatalogDatabase[]): void {
    createFixture({ catalog: { databases }});
}

function rejectionOf(databases: readonly CrawlioCatalogDatabase[]): string {
    return messageThrownBy(() => createWith(databases));
}

function afterValidDatabase(database: CrawlioCatalogDatabase): CrawlioCatalogDatabase[] {
    return [{ name: OTHER_DATABASE, tables: ['inventory']}, database];
}

function databaseListing(tables: readonly string[]): CrawlioCatalogDatabase[] {
    return [{ name: LISTED_DATABASE, tables }];
}

describe('Glue catalog validation', () => {
    describe('a database that is not exclusive', () => {
        it.each(DATABASES_WITHOUT_TABLES)('is rejected when it %s, naming the database', (_label, database) => {
            const message = rejectionOf(afterValidDatabase(database));

            expect(message).toContain('catalog.databases[1]');
            expect(message).toMatch(/tables/);
        });

        it('is accepted when it lists a table', () => {
            expect(() => createWith([{ name: LISTED_DATABASE, tables: ['inventory'], exclusive: false }])).not.toThrow();
        });
    });

    describe('an exclusive database', () => {
        it('is accepted without tables', () => {
            expect(() => createWith([{ name: LISTED_DATABASE, exclusive: true }])).not.toThrow();
        });

        it.each(TABLES_OF_AN_EXCLUSIVE_DATABASE)('is rejected when it also lists %s, saying to drop one of them', (_label, tables) => {
            const message = rejectionOf(afterValidDatabase({ name: LISTED_DATABASE, exclusive: true, tables }));

            expect(message).toContain('catalog.databases[1]');
            expect(message).toContain('exclusive');
            expect(message).toContain('tables');
            expect(message).toMatch(/drop/i);
        });
    });

    describe('duplicate names', () => {
        it('rejects a database listed twice naming the second entry and the database', () => {
            const message = rejectionOf([
                { name: LISTED_DATABASE, tables: ['inventory']},
                { name: OTHER_DATABASE, tables: ['inventory']},
                { name: LISTED_DATABASE, tables: ['rates']}
            ]);

            expect(message).toContain('catalog.databases[2]');
            expect(message).toContain(LISTED_DATABASE);
        });

        it('rejects a database listed twice even when one entry is exclusive', () => {
            const message = rejectionOf([
                { name: LISTED_DATABASE, tables: ['inventory']},
                { name: LISTED_DATABASE, exclusive: true }
            ]);

            expect(message).toContain('catalog.databases[1]');
            expect(message).toContain(LISTED_DATABASE);
        });

        it('rejects a table listed twice in one database naming the second entry and the table', () => {
            const message = rejectionOf([
                { name: OTHER_DATABASE, tables: ['inventory']},
                { name: LISTED_DATABASE, tables: ['inventory', 'rates', 'inventory']}
            ]);

            expect(message).toContain('catalog.databases[1].tables[2]');
            expect(message).toContain('inventory');
        });

        it('accepts the same table name in two databases', () => {
            expect(() =>
                createWith([
                    { name: LISTED_DATABASE, tables: ['inventory']},
                    { name: OTHER_DATABASE, tables: ['inventory']}
                ])
            ).not.toThrow();
        });

    });

    describe('names outside the GlueName pattern', () => {
        it.each(NAMES_OUTSIDE_THE_GLUE_NAME_PATTERN)('rejects a database name with %s naming the path and the value', (_label, name) => {
            const message = rejectionOf(afterValidDatabase({ name, tables: ['inventory']}));

            expect(message).toContain('catalog.databases[1]');
            expect(message).toContain(name);
        });

        it.each(NAMES_OUTSIDE_THE_GLUE_NAME_PATTERN)('rejects a table name with %s naming the path and the value', (_label, name) => {
            const message = rejectionOf(databaseListing(['inventory', name]));

            expect(message).toContain('catalog.databases[0].tables[1]');
            expect(message).toContain(name);
        });

        it('rejects an empty database name naming the path', () => {
            expect(rejectionOf(afterValidDatabase({ name: '', tables: ['inventory']}))).toContain('catalog.databases[1]');
        });

        it('rejects an empty table name naming the path', () => {
            expect(rejectionOf(databaseListing(['inventory', '']))).toContain('catalog.databases[0].tables[1]');
        });

        it('rejects a database name longer than 255 characters naming the path', () => {
            const message = rejectionOf(afterValidDatabase({ name: 'a'.repeat(MAXIMUM_NAME_LENGTH + 1), tables: ['inventory']}));

            expect(message).toContain('catalog.databases[1]');
        });

        it('rejects a table name longer than 255 characters naming the path', () => {
            const message = rejectionOf(databaseListing(['inventory', 'a'.repeat(MAXIMUM_NAME_LENGTH + 1)]));

            expect(message).toContain('catalog.databases[0].tables[1]');
        });

        it('says which characters a name may use', () => {
            const message = rejectionOf(databaseListing(['Inventory']));

            expect(message).toMatch(/a-z0-9_/);
        });

        it.each(NAMES_INSIDE_THE_GLUE_NAME_PATTERN)('accepts a database name of %s', (_label, name) => {
            expect(() => createWith([{ name, tables: ['inventory']}])).not.toThrow();
        });

        it.each(NAMES_INSIDE_THE_GLUE_NAME_PATTERN)('accepts a table name of %s', (_label, name) => {
            expect(() => createWith(databaseListing([name]))).not.toThrow();
        });
    });

    describe('IAM pattern characters in names', () => {
        it.each(PATTERN_CHARACTER_NAMES)('rejects a database name with %s naming the path and the value', (_label, name) => {
            const message = rejectionOf(afterValidDatabase({ name, tables: ['inventory']}));

            expect(message).toContain('catalog.databases[1]');
            expect(message).toContain(name);
        });

        it.each(PATTERN_CHARACTER_NAMES)('rejects a table name with %s naming the path and the value', (_label, name) => {
            const message = rejectionOf(databaseListing(['inventory', name]));

            expect(message).toContain('catalog.databases[0].tables[1]');
            expect(message).toContain(name);
        });

        it('rejects a table named * naming the path and the value', () => {
            const message = rejectionOf(databaseListing(['*']));

            expect(message).toContain('catalog.databases[0].tables[0]');
            expect(message).toContain('"*"');
        });
    });
});
