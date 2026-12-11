import { TableMode } from '../src';
import { ConfigDocument, JsonObject } from './support/ConfigDocument';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { documentWithTables, parquetTable } from './support/TableDocuments';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

const LAKE = 's3://example-lake/lake/';
const ARCHIVE_DATABASE = 'example_archive';
const MANY_TABLES = 500;

function numberedTables(count: number): JsonObject[] {
    return Array.from({ length: count }, (_table, index) => parquetTable(`table_${index}`, `${LAKE}table_${index}/`));
}

function tableInMode(mode: TableMode, name: string, location: string, extraSettings: JsonObject = {}): JsonObject {
    return parquetTable(name, location, { mode, ...extraSettings });
}

function documentWithShadowDefaults(...tables: JsonObject[]): JsonObject {
    return ConfigDocument.valid().set('/defaults/mode', 'shadow').set('/tables', tables).build();
}

describe('table location overlap', () => {
    const overlappingLocations = [
        { description: 'identical locations', first: `${LAKE}inventory/`, second: `${LAKE}inventory/` },
        { description: 'an earlier location that is a prefix of a later one', first: LAKE, second: `${LAKE}inventory/` },
        { description: 'a later location that is a prefix of an earlier one', first: `${LAKE}inventory/`, second: LAKE },
        { description: 'a location nested several levels below another', first: `${LAKE}inventory/`, second: `${LAKE}inventory/2024/daily/` }
    ];

    const separateLocations = [
        { description: 'prefixes that differ by a trailing letter', first: `${LAKE}rate/`, second: `${LAKE}rates/` },
        { description: 'the same prefixes in the opposite order', first: `${LAKE}rates/`, second: `${LAKE}rate/` },
        { description: 'sibling prefixes', first: `${LAKE}inventory/`, second: `${LAKE}customers/` },
        { description: 'a prefix that continues another name after a hyphen', first: `${LAKE}inventory/`, second: `${LAKE}inventory-archive/` },
        { description: 'the same prefix in different buckets', first: 's3://example-lake/lake/inventory/', second: 's3://example-archive/lake/inventory/' },
        { description: 'buckets where one name starts with the other', first: 's3://example-lake/lake/', second: 's3://example-lake-archive/lake/' },
        { description: 'a folder name that continues after the letters of another', first: 's3://example-lake/lake/', second: 's3://example-lake/lakehouse/' },
        { description: 'prefixes that differ only in letter case', first: `${LAKE}Inventory/`, second: `${LAKE}inventory/` },
        { description: 'a nested prefix under a different letter case', first: `${LAKE}Inventory/`, second: `${LAKE}inventory/2024/` },
        { description: 'buckets that differ only by a dot and a hyphen', first: 's3://example.lake/lake/', second: 's3://example-lake/lake/' }
    ];

    it.each(overlappingLocations)('rejects $description', ({ first, second }) => {
        const document = documentWithTables(parquetTable('first_table', first), parquetTable('second_table', second));

        expectErrorAt(document, '/tables/1/location', 'overlap', '/tables/0/location');
    });

    it.each(separateLocations)('accepts $description', ({ first, second }) => {
        const document = documentWithTables(parquetTable('first_table', first), parquetTable('second_table', second));

        expectAccepted(document);
    });

    it('reports an overlapping pair once, at the later table', () => {
        const document = documentWithTables(parquetTable('first_table', LAKE), parquetTable('second_table', `${LAKE}inventory/`));

        const errors = errorsOf(document);

        expect(errors).toHaveLength(1);
    });

    it('reports the overlap between tables that are not neighbours', () => {
        const document = documentWithTables(
            parquetTable('first_table', `${LAKE}inventory/`),
            parquetTable('second_table', `${LAKE}rates/`),
            parquetTable('third_table', `${LAKE}inventory/2024/`)
        );

        expectErrorAt(document, '/tables/2/location', 'overlap', '/tables/0/location');
    });

    it('reports every table that overlaps an earlier one', () => {
        const document = documentWithTables(
            parquetTable('first_table', `${LAKE}inventory/`),
            parquetTable('second_table', `${LAKE}inventory/`),
            parquetTable('third_table', `${LAKE}inventory/`)
        );

        expectErrorAt(document, '/tables/1/location', 'overlap');
        expectErrorAt(document, '/tables/2/location', 'overlap');
    });

    it('reports each child of an earlier parent location once', () => {
        const document = documentWithTables(
            parquetTable('parent_table', LAKE),
            parquetTable('first_child', `${LAKE}inventory/`),
            parquetTable('second_child', `${LAKE}rates/`)
        );

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/tables/1/location', 'overlap', '/tables/0/location'),
            errorAt('/tables/2/location', 'overlap', '/tables/0/location')
        ]));
    });

    it('reports a parent location after its children at the parent only', () => {
        const document = documentWithTables(
            parquetTable('first_child', `${LAKE}inventory/`),
            parquetTable('second_child', `${LAKE}rates/`),
            parquetTable('parent_table', LAKE)
        );

        const errors = errorsOf(document);

        expect(errors.length).toBeGreaterThan(0);
        expect(errors.filter((error) => !error.startsWith('/tables/2/location: '))).toEqual([]);
    });
});

describe('table location overlap and name uniqueness across many tables', () => {
    it('accepts many tables with distinct locations', () => {
        const document = documentWithTables(...numberedTables(MANY_TABLES));

        expectAccepted(document);
    });

    it('finds an overlap between the first and the last of many tables', () => {
        const document = documentWithTables(...numberedTables(MANY_TABLES), parquetTable('late_table', `${LAKE}table_0/2024/`));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(`/tables/${MANY_TABLES}/location`, 'overlap', '/tables/0/location')]);
    });

    it('finds a duplicate name between the first and the last of many tables', () => {
        const document = documentWithTables(...numberedTables(MANY_TABLES), parquetTable('table_0', `${LAKE}late_table/`));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(`/tables/${MANY_TABLES}/name`, 'duplicate')]);
    });
});

describe('table name uniqueness per database', () => {
    const rejections: Rejection[] = [
        rejection(
            'the same name twice in the default database',
            documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('inventory', `${LAKE}two/`)),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'a later table naming the default database explicitly',
            documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('inventory', `${LAKE}two/`, { database: 'example_lake' })),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'an earlier table naming the default database explicitly',
            documentWithTables(parquetTable('inventory', `${LAKE}one/`, { database: 'example_lake' }), parquetTable('inventory', `${LAKE}two/`)),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'the same name twice in one explicit database',
            documentWithTables(
                parquetTable('inventory', `${LAKE}one/`, { database: ARCHIVE_DATABASE }),
                parquetTable('inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
            ),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'the same name twice in one shadow database',
            documentWithTables(
                tableInMode('shadow', 'inventory', `${LAKE}one/`, { database: ARCHIVE_DATABASE }),
                tableInMode('shadow', 'inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
            ),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'a repeated name separated by another table',
            documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('rates', `${LAKE}two/`), parquetTable('inventory', `${LAKE}three/`)),
            '/tables/2/name',
            'duplicate'
        ),
        rejection(
            'a shadow table in the explicit database of an active table with the same name',
            documentWithTables(
                parquetTable('inventory', `${LAKE}one/`, { database: ARCHIVE_DATABASE }),
                tableInMode('shadow', 'inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
            ),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'an active table in the explicit database of an earlier shadow table with the same name',
            documentWithTables(
                tableInMode('shadow', 'inventory', `${LAKE}one/`, { database: ARCHIVE_DATABASE }),
                parquetTable('inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
            ),
            '/tables/1/name',
            'duplicate'
        ),
        rejection(
            'the same name twice when the name matches an Object prototype property',
            documentWithTables(parquetTable('__proto__', `${LAKE}one/`), parquetTable('__proto__', `${LAKE}two/`)),
            '/tables/1/name',
            'duplicate'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance(
            'the same name in the default database and another database',
            documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE }))
        ),
        acceptance(
            'the same name in two different explicit databases',
            documentWithTables(
                parquetTable('inventory', `${LAKE}one/`, { database: 'example_alpha' }),
                parquetTable('inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
            )
        ),
        acceptance(
            'different names in the same database',
            documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('rates', `${LAKE}two/`))
        ),
        acceptance(
            'a shadow table in the explicit database of an active table with another name',
            documentWithTables(
                parquetTable('rates', `${LAKE}one/`, { database: ARCHIVE_DATABASE }),
                tableInMode('shadow', 'inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
            )
        ),
        acceptance(
            'tables named after Object prototype properties',
            documentWithTables(parquetTable('constructor', `${LAKE}one/`), parquetTable('__proto__', `${LAKE}two/`))
        )
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });

    it('reports a duplicate name once, at the later table', () => {
        const document = documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('inventory', `${LAKE}two/`));

        const errors = errorsOf(document);

        expect(errors).toHaveLength(1);
    });

    it('reports the second and third of three duplicates', () => {
        const document = documentWithTables(
            parquetTable('inventory', `${LAKE}one/`),
            parquetTable('inventory', `${LAKE}two/`),
            parquetTable('inventory', `${LAKE}three/`)
        );

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/tables/1/name', 'duplicate'),
            errorAt('/tables/2/name', 'duplicate')
        ]));
    });
});

describe('shadow tables', () => {
    const rejections: Rejection[] = [
        rejection(
            'a shadow table without its own database',
            documentWithTables(tableInMode('shadow', 'inventory', `${LAKE}inventory/`)),
            '/tables/0/database',
            'shadow'
        ),
        rejection(
            'a shadow table in the default database',
            documentWithTables(tableInMode('shadow', 'inventory', `${LAKE}inventory/`, { database: 'example_lake' })),
            '/tables/0/database',
            'shadow'
        ),
        rejection(
            'a later shadow table without its own database',
            documentWithTables(parquetTable('rates', `${LAKE}rates/`), tableInMode('shadow', 'inventory', `${LAKE}inventory/`)),
            '/tables/1/database',
            'shadow'
        ),
        rejection(
            'a table inheriting shadow mode without its own database',
            documentWithShadowDefaults(parquetTable('inventory', `${LAKE}inventory/`)),
            '/tables/0/database',
            'shadow'
        ),
        rejection(
            'a table inheriting shadow mode in the default database',
            documentWithShadowDefaults(parquetTable('inventory', `${LAKE}inventory/`, { database: 'example_lake' })),
            '/tables/0/database',
            'shadow'
        ),
        rejection(
            'the second of two tables inheriting shadow mode',
            documentWithShadowDefaults(
                parquetTable('inventory', `${LAKE}inventory/`, { database: ARCHIVE_DATABASE }),
                parquetTable('rates', `${LAKE}rates/`)
            ),
            '/tables/1/database',
            'shadow'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance(
            'a shadow table in a different database',
            documentWithTables(tableInMode('shadow', 'inventory', `${LAKE}inventory/`, { database: ARCHIVE_DATABASE }))
        ),
        acceptance(
            'a shadow table sharing the name of an active table',
            documentWithTables(
                parquetTable('inventory', `${LAKE}inventory/`),
                tableInMode('shadow', 'inventory', `${LAKE}inventory-shadow/`, { database: ARCHIVE_DATABASE })
            )
        ),
        acceptance(
            'an active table naming the default database explicitly',
            documentWithTables(tableInMode('active', 'inventory', `${LAKE}inventory/`, { database: 'example_lake' }))
        ),
        acceptance(
            'an active table in a different database',
            documentWithTables(tableInMode('active', 'inventory', `${LAKE}inventory/`, { database: ARCHIVE_DATABASE }))
        ),
        acceptance(
            'shadow defaults where every table has its own database',
            documentWithShadowDefaults(
                parquetTable('inventory', `${LAKE}inventory/`, { database: ARCHIVE_DATABASE }),
                parquetTable('rates', `${LAKE}rates/`, { database: 'example_alpha' })
            )
        ),
        acceptance(
            'a table opting back to active mode under shadow defaults',
            documentWithShadowDefaults(tableInMode('active', 'inventory', `${LAKE}inventory/`))
        )
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });

    it('reports a misplaced shadow table once', () => {
        const document = documentWithTables(tableInMode('shadow', 'inventory', `${LAKE}inventory/`));

        const errors = errorsOf(document);

        expect(errors).toHaveLength(1);
    });
});

describe('semantic rules applied together', () => {
    it('report every rule that a single table breaks', () => {
        const document = documentWithTables(
            parquetTable('inventory', `${LAKE}inventory/`),
            tableInMode('shadow', 'inventory', `${LAKE}inventory/2024/`)
        );

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/tables/1/location', 'overlap'),
            errorAt('/tables/1/name', 'duplicate'),
            errorAt('/tables/1/database', 'shadow')
        ]));
    });
});

describe('semantic error messages', () => {
    it('name the table and the default database of a duplicate', () => {
        const document = documentWithTables(parquetTable('inventory', `${LAKE}one/`), parquetTable('inventory', `${LAKE}two/`));

        expectErrorAt(document, '/tables/1/name', 'duplicate', 'inventory', 'example_lake');
    });

    it('name the table and the explicit database of a duplicate', () => {
        const document = documentWithTables(
            parquetTable('inventory', `${LAKE}one/`, { database: ARCHIVE_DATABASE }),
            parquetTable('inventory', `${LAKE}two/`, { database: ARCHIVE_DATABASE })
        );

        expectErrorAt(document, '/tables/1/name', 'duplicate', 'inventory', ARCHIVE_DATABASE);
    });

    it('name the default database that a shadow table must differ from', () => {
        const document = documentWithTables(tableInMode('shadow', 'inventory', `${LAKE}inventory/`));

        expectErrorAt(document, '/tables/0/database', 'shadow', 'example_lake');
    });
});
