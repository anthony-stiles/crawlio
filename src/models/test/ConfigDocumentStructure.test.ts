import { Compression } from '../src';
import { JsonObject, documentWith, documentWithout } from './support/ConfigDocument';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { ALL_EVENT_ORIGINS, ALL_EVENT_TYPES, ALL_TABLE_MODES, FILTER_LISTS } from './support/ConfigVocabulary';
import { expectAccepted, expectErrorAt, expectErrorWithin } from './support/ValidationExpectations';

interface SinkUnderTest {
    readonly name: string;
    readonly path: string;
}

interface BusName {
    readonly description: string;
    readonly text: string;
}

const COMPRESSIONS: Compression[] = ['none', 'gzip'];

const SINKS_UNDER_TEST: SinkUnderTest[] = [
    { name: 'a log sink', path: '/sinks/0' },
    { name: 'an eventbridge sink', path: '/sinks/1' }
];

const FILTER_VALUES = FILTER_LISTS.flatMap(({ name, allowedValues }) => allowedValues.map((value) => ({ name, value })));

function locationInBucket(bucket: string): string {
    return `s3://${bucket}/lake/inventory/`;
}

function filterOf(listName: string, values: readonly string[]): JsonObject {
    return {
        [listName]: [...values]
    };
}

describe('document root', () => {
    const rejections: Rejection[] = [
        rejection('a missing version', documentWithout('/version'), '/', 'version'),
        rejection('version 2', documentWith('/version', 2), '/version'),
        rejection('a version written as a string', documentWith('/version', '1'), '/version'),
        rejection('a missing deployment', documentWithout('/deployment'), '/', 'deployment'),
        rejection('a deployment with uppercase and underscore', documentWith('/deployment', 'Example_Prod'), '/deployment'),
        rejection('a single character deployment', documentWith('/deployment', 'a'), '/deployment'),
        rejection('a deployment starting with a hyphen', documentWith('/deployment', '-example'), '/deployment'),
        rejection('a 64 character deployment', documentWith('/deployment', 'a'.repeat(64)), '/deployment'),
        rejection('missing defaults', documentWithout('/defaults'), '/', 'defaults'),
        rejection('defaults that are not an object', documentWith('/defaults', []), '/defaults'),
        rejection('missing tables', documentWithout('/tables'), '/', 'tables'),
        rejection('an empty tables list', documentWith('/tables', []), '/tables'),
        rejection('tables that are not a list', documentWith('/tables', 'inventory'), '/tables'),
        rejection('sinks that are not a list', documentWith('/sinks', 'log'), '/sinks')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a two character deployment', documentWith('/deployment', 'ab')),
        acceptance('a 63 character deployment', documentWith('/deployment', 'a'.repeat(63))),
        acceptance('a deployment with digits and hyphens', documentWith('/deployment', '2-example-prod-9'))
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });
});

describe('defaults', () => {
    const rejections: Rejection[] = [
        rejection('missing database', documentWithout('/defaults/database'), '/defaults', 'database'),
        rejection('a database with uppercase and hyphen', documentWith('/defaults/database', 'Example-Lake'), '/defaults/database'),
        rejection('an empty database', documentWith('/defaults/database', ''), '/defaults/database'),
        rejection('a 256 character database', documentWith('/defaults/database', 'a'.repeat(256)), '/defaults/database')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a 255 character database', documentWith('/defaults/database', 'a'.repeat(255))),
        acceptance('defaults holding only a database', documentWith('/defaults', { database: 'example_lake' }))
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });

    it.each([
        { value: 'inventory', property: 'name' },
        { value: 's3://example-lake/lake/inventory/', property: 'location' },
        { value: { type: 'parquet' }, property: 'format' },
        { value: [{ name: 'item_id', type: 'bigint' }], property: 'columns' },
        { value: ['**/*.tmp'], property: 'exclude' }
    ])('rejects the table-only property $property', ({ value, property }) => {
        const document = documentWith(`/defaults/${property}`, value);

        expectErrorAt(document, '/defaults', property);
    });
});

describe('table identity', () => {
    const rejections: Rejection[] = [
        rejection('a missing name', documentWithout('/tables/0/name'), '/tables/0', 'name'),
        rejection('a missing location', documentWithout('/tables/0/location'), '/tables/0', 'location'),
        rejection('a missing format', documentWithout('/tables/0/format'), '/tables/0', 'format'),
        rejection('a name with uppercase', documentWith('/tables/0/name', 'Inventory'), '/tables/0/name'),
        rejection('a name with a hyphen', documentWith('/tables/0/name', 'daily-inventory'), '/tables/0/name'),
        rejection('an empty name', documentWith('/tables/0/name', ''), '/tables/0/name'),
        rejection('a 256 character name', documentWith('/tables/0/name', 'a'.repeat(256)), '/tables/0/name'),
        rejection('a database with uppercase and hyphen', documentWith('/tables/0/database', 'Example-Lake'), '/tables/0/database'),
        rejection('a location without a trailing slash', documentWith('/tables/0/location', 's3://example-lake/lake/inventory'), '/tables/0/location'),
        rejection('a location with an https scheme', documentWith('/tables/0/location', 'https://example-lake/lake/inventory/'), '/tables/0/location'),
        rejection('a location with an uppercase bucket', documentWith('/tables/0/location', locationInBucket('Example-Lake')), '/tables/0/location'),
        rejection('a location with a two character bucket', documentWith('/tables/0/location', locationInBucket('ab')), '/tables/0/location'),
        rejection('a location with a 64 character bucket', documentWith('/tables/0/location', locationInBucket('a'.repeat(64))), '/tables/0/location'),
        rejection('a location with a bucket ending in a hyphen', documentWith('/tables/0/location', locationInBucket('example-lake-')), '/tables/0/location'),
        rejection('a location with an empty prefix segment', documentWith('/tables/0/location', 's3://example-lake/lake//inventory/'), '/tables/0/location'),
        rejection('exclude patterns containing an empty string', documentWith('/tables/2/exclude', ['']), '/tables/2/exclude/0')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a three character bucket', documentWith('/tables/0/location', locationInBucket('abc'))),
        acceptance('a 63 character bucket', documentWith('/tables/0/location', locationInBucket('a'.repeat(63)))),
        acceptance('a bucket with dots', documentWith('/tables/0/location', locationInBucket('example.lake.data'))),
        acceptance('a deeply nested prefix', documentWith('/tables/0/location', 's3://example-lake/lake/2024/inventory/daily/')),
        acceptance('a 255 character name', documentWith('/tables/0/name', 'a'.repeat(255))),
        acceptance('a name with digits and underscores', documentWith('/tables/0/name', 'inventory_2024_v2')),
        acceptance('an empty exclude list', documentWith('/tables/2/exclude', []))
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });
});

describe('table columns', () => {
    const rejections: Rejection[] = [
        rejection('a csv table without columns', documentWithout('/tables/1/columns'), '/tables/1', 'columns'),
        rejection('a csv table with an empty column list', documentWith('/tables/1/columns', []), '/tables/1/columns'),
        rejection('a parquet table with an empty column list', documentWith('/tables/0/columns', []), '/tables/0/columns'),
        rejection('a column without a name', documentWithout('/tables/1/columns/0/name'), '/tables/1/columns/0', 'name'),
        rejection('a column without a type', documentWithout('/tables/1/columns/0/type'), '/tables/1/columns/0', 'type'),
        rejection('a column with an empty name', documentWith('/tables/1/columns/0/name', ''), '/tables/1/columns/0/name'),
        rejection('a column with an empty type', documentWith('/tables/1/columns/0/type', ''), '/tables/1/columns/0/type')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a parquet table with baseline columns', documentWith('/tables/0/columns', [{ name: 'item_id', type: 'bigint' }])),
        acceptance('a json table with baseline columns', documentWith('/tables/2/columns', [{ name: 'item_id', type: 'bigint' }])),
        acceptance('parameterised and nested hive types', documentWith('/tables/1/columns', [
            { name: 'amount', type: 'decimal(10,2)' },
            { name: 'details', type: 'struct<code:string,tags:array<string>>' }
        ])),
        acceptance('a csv table with a single column', documentWithout('/tables/1/columns/1'))
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });
});

describe('table formats', () => {
    const rejections: Rejection[] = [
        rejection('a parquet format with compression', documentWith('/tables/0/format', { type: 'parquet', compression: 'gzip' }), '/tables/0/format', 'compression'),
        rejection('a parquet format with a delimiter', documentWith('/tables/0/format', { type: 'parquet', delimiter: ',' }), '/tables/0/format', 'delimiter'),
        rejection('a json format with a delimiter', documentWith('/tables/2/format', { type: 'json', delimiter: ',' }), '/tables/2/format', 'delimiter'),
        rejection('a json format with header lines', documentWith('/tables/2/format', { type: 'json', headerLines: 1 }), '/tables/2/format', 'headerLines'),
        rejection('an empty csv delimiter', documentWith('/tables/1/format/delimiter', ''), '/tables/1/format/delimiter'),
        rejection('a two character csv delimiter', documentWith('/tables/1/format/delimiter', ',,'), '/tables/1/format/delimiter'),
        rejection('two csv header lines', documentWith('/tables/1/format/headerLines', 2), '/tables/1/format/headerLines'),
        rejection('negative csv header lines', documentWith('/tables/1/format/headerLines', -1), '/tables/1/format/headerLines'),
        rejection('a fractional number of csv header lines', documentWith('/tables/1/format/headerLines', 0.5), '/tables/1/format/headerLines'),
        rejection('a two character csv quote character', documentWith('/tables/1/format/quoteChar', '""'), '/tables/1/format/quoteChar'),
        rejection('an empty csv quote character', documentWith('/tables/1/format/quoteChar', ''), '/tables/1/format/quoteChar'),
        rejection('bzip2 csv compression', documentWith('/tables/1/format/compression', 'bzip2'), '/tables/1/format/compression'),
        rejection('zstd json compression', documentWith('/tables/2/format/compression', 'zstd'), '/tables/2/format/compression')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a csv format without header lines', documentWith('/tables/1/format/headerLines', 0)),
        acceptance('a csv format with a null quote character', documentWith('/tables/1/format/quoteChar', null)),
        acceptance('a csv format with a double quote character', documentWith('/tables/1/format/quoteChar', '"')),
        acceptance('a csv format with a tab delimiter', documentWith('/tables/1/format/delimiter', '\t')),
        acceptance('a csv format with a pipe delimiter', documentWith('/tables/1/format/delimiter', '|')),
        acceptance('a csv format with only its type', documentWith('/tables/1/format', { type: 'csv' })),
        acceptance('a json format with only its type', documentWith('/tables/2/format', { type: 'json' })),
        ...COMPRESSIONS.flatMap((compression) => [
            acceptance(`a csv format with ${compression} compression`, documentWith('/tables/1/format/compression', compression)),
            acceptance(`a json format with ${compression} compression`, documentWith('/tables/2/format/compression', compression))
        ])
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });

    it.each([
        { description: 'an unknown format type', document: documentWith('/tables/0/format', { type: 'avro' }) },
        { description: 'a missing format type', document: documentWith('/tables/0/format', {}) }
    ])('rejects $description inside the format', ({ document }) => {
        expectErrorWithin(document, '/tables/0/format');
    });
});

describe('sinks', () => {
    const rejections: Rejection[] = [
        rejection('a log sink with a bus name', documentWith('/sinks/0/busName', 'crawlio-events'), '/sinks/0', 'busName'),
        rejection('an eventbridge sink without a bus name', documentWithout('/sinks/1/busName'), '/sinks/1', 'busName'),
        rejection('an eventbridge sink with an empty bus name', documentWith('/sinks/1/busName', ''), '/sinks/1/busName'),
        rejection('an eventbridge sink with a bus name of spaces', documentWith('/sinks/1/busName', '   '), '/sinks/1/busName'),
        rejection('an eventbridge sink with a bus name of a tab and a line feed', documentWith('/sinks/1/busName', '\t\n'), '/sinks/1/busName'),
        rejection('an eventbridge sink with a bus name of every ASCII whitespace', documentWith('/sinks/1/busName', ' \t\n\r\u000b\u000c'), '/sinks/1/busName'),
        rejection('a log sink with a top-level events list', documentWith('/sinks/0/events', ['SchemaChanged']), '/sinks/0', 'events'),
        rejection(
            'an eventbridge sink with a top-level events list',
            documentWith('/sinks/1', {
                type: 'eventbridge',
                busName: 'crawlio-events',
                events: ['SchemaChanged']
            }),
            '/sinks/1',
            'events'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance('no sinks', documentWithout('/sinks')),
        acceptance('only a log sink', documentWith('/sinks', [{ type: 'log' }])),
        acceptance('the default event bus name', documentWith('/sinks/1/busName', '$default-bus'))
    ];

    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });

    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });

    it.each([
        { description: 'an unknown sink type', document: documentWith('/sinks/0', { type: 'webhook', url: 'https://example.invalid/hook' }) },
        { description: 'a missing sink type', document: documentWith('/sinks/0', { busName: 'crawlio-events' }) }
    ])('rejects $description inside the sink', ({ document }) => {
        expectErrorWithin(document, '/sinks/0');
    });
});

describe('event bus name made only of whitespace', () => {
    const blankBusNames: BusName[] = [
        { description: 'a non-breaking space', text: '\u00a0' },
        { description: 'an ideographic space', text: '\u3000' },
        { description: 'a next line character', text: '\u0085' },
        { description: 'a file separator', text: '\u001c' },
        { description: 'a line separator', text: '\u2028' },
        { description: 'an em quad', text: '\u2003' },
        { description: 'every kind of whitespace mixed', text: ' \u00a0\t\u3000\n\u2000\u200a\u0085' }
    ];

    const visibleBusNames: BusName[] = [
        { description: 'a zero width space', text: '\u200b' },
        { description: 'a byte order mark', text: '\ufeff' },
        { description: 'a Mongolian vowel separator', text: '\u180e' },
        { description: 'a null character', text: '\u0000' },
        { description: 'a name with surrounding spaces', text: ' crawlio-events ' }
    ];

    it.each(blankBusNames)('rejects $description', ({ text }) => {
        expectErrorAt(documentWith('/sinks/1/busName', text), '/sinks/1/busName');
    });

    it.each(visibleBusNames)('accepts $description', ({ text }) => {
        expectAccepted(documentWith('/sinks/1/busName', text));
    });

    it('rejects a blank bus name of a later sink at the position of that sink', () => {
        const document = documentWith('/sinks', [
            { type: 'log' },
            { type: 'eventbridge', busName: 'crawlio-events' },
            { type: 'eventbridge', busName: '\u00a0' }
        ]);

        expectErrorAt(document, '/sinks/2/busName');
    });
});

describe.each(SINKS_UNDER_TEST)('filter on $name', ({ path }) => {
    const filterPath = `${path}/filter`;

    it('accepts a sink without a filter', () => {
        const document = documentWithout(filterPath);

        expectAccepted(document);
    });

    it('accepts an empty filter', () => {
        const document = documentWith(filterPath, {});

        expectAccepted(document);
    });

    it('accepts a filter holding every list with every allowed value', () => {
        const document = documentWith(filterPath, { events: ALL_EVENT_TYPES, origins: ALL_EVENT_ORIGINS, modes: ALL_TABLE_MODES });

        expectAccepted(document);
    });

    it.each(FILTER_VALUES)('accepts $value as the only item of the $name list', ({ name, value }) => {
        const document = documentWith(filterPath, filterOf(name, [value]));

        expectAccepted(document);
    });

    it.each(FILTER_LISTS)('accepts every allowed value together in the $name list', ({ name, allowedValues }) => {
        const document = documentWith(filterPath, filterOf(name, allowedValues));

        expectAccepted(document);
    });

    it.each(FILTER_LISTS)('rejects an unknown value in the $name list', ({ name, unknownValue }) => {
        const document = documentWith(filterPath, filterOf(name, [unknownValue]));

        expectErrorAt(document, `${filterPath}/${name}/0`);
    });

    it.each(FILTER_LISTS)('rejects an unknown value after a valid one in the $name list', ({ name, allowedValues, unknownValue }) => {
        const document = documentWith(filterPath, filterOf(name, [allowedValues[0], unknownValue]));

        expectErrorAt(document, `${filterPath}/${name}/1`);
    });

    it.each(FILTER_LISTS)('rejects an empty $name list', ({ name }) => {
        const document = documentWith(filterPath, filterOf(name, []));

        expectErrorAt(document, `${filterPath}/${name}`);
    });

    it.each(FILTER_LISTS)('rejects adjacent duplicates in the $name list', ({ name, allowedValues }) => {
        const document = documentWith(filterPath, filterOf(name, [allowedValues[0], allowedValues[0]]));

        expectErrorAt(document, `${filterPath}/${name}`);
    });

    it.each(FILTER_LISTS)('rejects separated duplicates in the $name list', ({ name, allowedValues }) => {
        const document = documentWith(filterPath, filterOf(name, [allowedValues[0], allowedValues[1], allowedValues[0]]));

        expectErrorAt(document, `${filterPath}/${name}`);
    });

    it.each(FILTER_LISTS)('rejects a single value written outside a list for $name', ({ name, allowedValues }) => {
        const document = documentWith(filterPath, { [name]: allowedValues[0] });

        expectErrorAt(document, `${filterPath}/${name}`);
    });

    it.each([
        { description: 'an event type in lowercase', filter: filterOf('events', ['partitionavailable']), listPointer: '/events/0' },
        { description: 'a table mode in the origins list', filter: filterOf('origins', ['active']), listPointer: '/origins/0' },
        { description: 'an event origin in the modes list', filter: filterOf('modes', ['reconcile']), listPointer: '/modes/0' }
    ])('rejects $description', ({ filter, listPointer }) => {
        const document = documentWith(filterPath, filter);

        expectErrorAt(document, `${filterPath}${listPointer}`);
    });

    it.each(['type', 'busName'])('rejects the sink property %s inside the filter', (property) => {
        const document = documentWith(filterPath, { [property]: 'crawlio-events' });

        expectErrorAt(document, filterPath, property);
    });

    it.each([
        { filter: 'all', description: 'a string' },
        { filter: ['PartitionAvailable'], description: 'a list' },
        { filter: null, description: 'null' },
        { filter: 1, description: 'a number' }
    ])('rejects $description as the filter', ({ filter }) => {
        const document = documentWith(filterPath, filter);

        expectErrorAt(document, filterPath);
    });
});

describe('unexpected properties', () => {
    const UNEXPECTED = 'unexpectedProperty';

    const rejections: Rejection[] = [
        rejection('at the root', documentWith(`/${UNEXPECTED}`, true), '/', UNEXPECTED),
        rejection('in defaults', documentWith(`/defaults/${UNEXPECTED}`, true), '/defaults', UNEXPECTED),
        rejection('in a table', documentWith(`/tables/0/${UNEXPECTED}`, true), '/tables/0', UNEXPECTED),
        rejection('in a parquet format', documentWith(`/tables/0/format/${UNEXPECTED}`, true), '/tables/0/format', UNEXPECTED),
        rejection('in a csv format', documentWith(`/tables/1/format/${UNEXPECTED}`, true), '/tables/1/format', UNEXPECTED),
        rejection('in a json format', documentWith(`/tables/2/format/${UNEXPECTED}`, true), '/tables/2/format', UNEXPECTED),
        rejection('in a column', documentWith(`/tables/1/columns/0/${UNEXPECTED}`, true), '/tables/1/columns/0', UNEXPECTED),
        rejection('in a log sink', documentWith(`/sinks/0/${UNEXPECTED}`, true), '/sinks/0', UNEXPECTED),
        rejection('in an eventbridge sink', documentWith(`/sinks/1/${UNEXPECTED}`, true), '/sinks/1', UNEXPECTED),
        rejection('in a log sink filter', documentWith('/sinks/0/filter', { [UNEXPECTED]: true }), '/sinks/0/filter', UNEXPECTED),
        rejection('in an eventbridge sink filter', documentWith(`/sinks/1/filter/${UNEXPECTED}`, true), '/sinks/1/filter', UNEXPECTED)
    ];

    it.each(rejections)('rejects an unexpected property $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });
});
