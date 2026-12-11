import { ConfigDocument, JsonObject } from './support/ConfigDocument';
import { lineBreaksIn } from './support/LineBreaks';
import { columnsNamed, partitionKeysNamed } from './support/TableDocuments';
import { ERROR_FORMAT, errorsOf } from './support/ValidationExpectations';

interface EscapedCharacter {
    readonly name: string;
    readonly character: string;
    readonly escaped: string;
}

interface ReportedViolation {
    readonly description: string;
    readonly document: JsonObject;
    readonly pointer: string;
    readonly shownFragments: readonly string[];
}

const FIRST_COLUMN_NAME = '/tables/1/columns/0/name';
const SECOND_COLUMN_NAME = '/tables/1/columns/1/name';

const UNPRINTABLE_CHARACTERS: EscapedCharacter[] = [
    { name: 'a line feed', character: '\n', escaped: '\\n' },
    { name: 'a carriage return', character: '\r', escaped: '\\r' },
    { name: 'a vertical tab', character: '\u000b', escaped: '\\u000b' },
    { name: 'a form feed', character: '\u000c', escaped: '\\f' },
    { name: 'a file separator', character: '\u001c', escaped: '\\u001c' },
    { name: 'a next line character', character: '\u0085', escaped: '\\u0085' },
    { name: 'a line separator', character: '\u2028', escaped: '\\u2028' },
    { name: 'a paragraph separator', character: '\u2029', escaped: '\\u2029' },
    { name: 'a tab', character: '\t', escaped: '\\t' },
    { name: 'a null character', character: '\u0000', escaped: '\\u0000' },
    { name: 'a lone surrogate', character: '\ud800', escaped: '\\ud800' }
];

const CSV_CHARACTERS: EscapedCharacter[] = UNPRINTABLE_CHARACTERS.filter(({ character }) => character !== '\n' && character !== '\r');

function duplicateColumnAround({ name, character, escaped }: EscapedCharacter): ReportedViolation {
    return {
        description: `a duplicate column name with ${name}`,
        document: ConfigDocument.valid().set('/tables/1/columns', columnsNamed(`a${character}b`, `A${character}B`)).build(),
        pointer: SECOND_COLUMN_NAME,
        shownFragments: [`"A${escaped}B"`, FIRST_COLUMN_NAME]
    };
}

function csvClashAround({ name, character, escaped }: EscapedCharacter): ReportedViolation {
    return {
        description: `a quote character equal to the delimiter with ${name}`,
        document: ConfigDocument.valid().set('/tables/1/format', { type: 'csv', delimiter: character, quoteChar: character }).build(),
        pointer: '/tables/1/format/quoteChar',
        shownFragments: [`"${escaped}"`]
    };
}

function timeZoneAround({ name, character, escaped }: EscapedCharacter, pointer: string): ReportedViolation {
    return {
        description: `an unknown time zone with ${name} at ${pointer}`,
        document: ConfigDocument.valid().set(pointer, `UTC${character}`).build(),
        pointer,
        shownFragments: [`"UTC${escaped}"`]
    };
}

function hiveTypeAround({ name, character, escaped }: EscapedCharacter): ReportedViolation {
    return {
        description: `an invalid Hive type with ${name}`,
        document: ConfigDocument.valid().set('/tables/1/columns', [{ name: 'payload', type: `int${character}int` }]).build(),
        pointer: '/tables/1/columns/0/type',
        shownFragments: [`"int${escaped}int"`]
    };
}

function partitionPatternAround({ name, character, escaped }: EscapedCharacter): ReportedViolation {
    return {
        description: `an uncompilable partition key pattern with ${name}`,
        document: ConfigDocument.valid()
            .set('/defaults/partitionKeys', [{ name: 'year', segment: 'year={value}', pattern: `(${character}` }])
            .build(),
        pointer: '/defaults/partitionKeys/0/pattern',
        shownFragments: [`"(${escaped}"`]
    };
}

const VIOLATIONS: ReportedViolation[] = [
    ...UNPRINTABLE_CHARACTERS.map(duplicateColumnAround),
    ...CSV_CHARACTERS.map(csvClashAround),
    ...UNPRINTABLE_CHARACTERS.map((character) => timeZoneAround(character, '/defaults/timezone')),
    ...UNPRINTABLE_CHARACTERS.map((character) => timeZoneAround(character, '/tables/2/timezone')),
    ...UNPRINTABLE_CHARACTERS.map(hiveTypeAround),
    ...UNPRINTABLE_CHARACTERS.map(partitionPatternAround),
    {
        description: 'a column with the name of a partition key',
        document: ConfigDocument.valid()
            .set('/defaults/partitionKeys', partitionKeysNamed('dt'))
            .set('/tables/1/columns', columnsNamed('DT'))
            .build(),
        pointer: FIRST_COLUMN_NAME,
        shownFragments: ['"DT"', 'partition key']
    },
    {
        description: 'a repeated default partition key',
        document: ConfigDocument.valid().set('/defaults/partitionKeys', partitionKeysNamed('year', 'year')).build(),
        pointer: '/defaults/partitionKeys/1/name',
        shownFragments: ['"year"', '/defaults/partitionKeys/0/name']
    },
    {
        description: 'a repeated partition key of a table',
        document: ConfigDocument.valid().set('/tables/2/partitionKeys', partitionKeysNamed('month', 'day', 'month')).build(),
        pointer: '/tables/2/partitionKeys/2/name',
        shownFragments: ['"month"', '/tables/2/partitionKeys/0/name']
    },
    {
        description: 'a repeated column in a json table',
        document: ConfigDocument.valid().set('/tables/2/columns', columnsNamed('item_id', 'ITEM_ID')).build(),
        pointer: '/tables/2/columns/1/name',
        shownFragments: ['"ITEM_ID"', '/tables/2/columns/0/name']
    }
];

function documentWithOneViolationPerRule(): JsonObject {
    return ConfigDocument.valid()
        .set('/tables/0/mode', 'shadow')
        .set('/tables/0/partitionKeys', [{ name: 'dt', segment: 'dt={value}', pattern: '(' }])
        .set('/tables/1/columns', columnsNamed('a', 'A'))
        .set('/tables/1/format', { type: 'csv', delimiter: ';', quoteChar: ';' })
        .set('/tables/2/name', 'rates')
        .set('/tables/2/location', 's3://example-lake/lake/rates/2024/')
        .set('/tables/2/columns', [{ name: 'payload', type: 'array<>' }])
        .set('/tables/2/timezone', 'Mars/Olympus')
        .set('/defaults/partitionKeys', partitionKeysNamed('year', 'year'))
        .set('/defaults/timezone', 'utc')
        .build();
}

function pointerOf(error: string): string {
    return error.slice(0, error.indexOf(': '));
}

describe('messages of the semantic rules', () => {
    it.each(VIOLATIONS)('reports $description as one error that starts with its pointer', ({ document, pointer }) => {
        const errors = errorsOf(document);

        expect(errors).toHaveLength(1);
        expect(errors[0].slice(0, pointer.length + 2)).toBe(`${pointer}: `);
    });

    it.each(VIOLATIONS)('shows the offending value of $description', ({ document, shownFragments }) => {
        const [error] = errorsOf(document);

        shownFragments.forEach((fragment) => expect(error).toContain(fragment));
    });

    it.each(VIOLATIONS)('keeps the message of $description on one line', ({ document }) => {
        const [error] = errorsOf(document);

        expect(lineBreaksIn(error)).toEqual([]);
        expect(error).toMatch(ERROR_FORMAT);
    });
});

describe('errors of several rules in one document', () => {
    it('reports one error for each violation and nothing else', () => {
        const document = documentWithOneViolationPerRule();

        const pointers = errorsOf(document).map(pointerOf);

        expect([...pointers].sort()).toEqual([
            '/defaults/partitionKeys/1/name',
            '/defaults/timezone',
            '/tables/0/database',
            '/tables/0/partitionKeys/0/pattern',
            '/tables/1/columns/1/name',
            '/tables/1/format/quoteChar',
            '/tables/2/columns/0/type',
            '/tables/2/location',
            '/tables/2/name',
            '/tables/2/timezone'
        ]);
    });

    it('reports the same errors in the same order every time', () => {
        const document = documentWithOneViolationPerRule();

        const firstRun = errorsOf(document);
        const secondRun = errorsOf(document);
        const runOnCopy = errorsOf(structuredClone(document));

        expect(secondRun).toEqual(firstRun);
        expect(runOnCopy).toEqual(firstRun);
    });

    it('reports the violations of every table in table order within each rule', () => {
        const document = ConfigDocument.valid()
            .set('/tables/1/columns', columnsNamed('a', 'A', 'a'))
            .set('/tables/2/columns', columnsNamed('b', 'B'))
            .set('/tables/1/timezone', 'Mars/Olympus')
            .set('/tables/0/timezone', 'Mars/Venus')
            .build();

        const pointers = errorsOf(document).map(pointerOf);

        expect(pointers).toEqual([
            '/tables/1/columns/1/name',
            '/tables/1/columns/2/name',
            '/tables/2/columns/1/name',
            '/tables/0/timezone',
            '/tables/1/timezone'
        ]);
    });
});
