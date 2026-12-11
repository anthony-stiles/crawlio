import { ConfigValidator } from '../src';
import { ConfigDocument, documentWith } from './support/ConfigDocument';
import { ACCEPTED_TYPE_GROUPS, HiveTypeCase, MAXIMUM_NESTING, NESTING_FORMS, REJECTED_TYPE_GROUPS, mixedNestedType, nestedType, structWithFields } from './support/HiveTypeCases';
import { COLUMN_TABLES, columnTypePointer, columnsTyped, documentWithColumnType, documentWithColumnTypes } from './support/HiveTypeDocuments';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface NestingBoundary {
    readonly description: string;
    readonly typeAtDepth: (depth: number) => string;
}

const CSV_TABLE_INDEX = 1;
const CSV_COLUMN_TYPE = columnTypePointer(CSV_TABLE_INDEX);
const validator = new ConfigValidator();
const FAR_BEYOND_MAXIMUM_NESTING = 1000;
const PATHOLOGICAL_NESTING = 50000;

const NESTING_BOUNDARIES: NestingBoundary[] = [
    ...NESTING_FORMS.map((form) => ({ description: `${form}s`, typeAtDepth: (depth: number) => nestedType(form, depth) })),
    { description: 'arrays, maps and structs alternating', typeAtDepth: mixedNestedType }
];

const TYPES_SHOWN_IN_QUOTES = ['array<>', 'decimal(0)', 'unknowntype', 'struct<a:int,A:string>', 'int int'];

const HUNDRED_KILOBYTES = 100 * 1024;
const ONE_SECOND_IN_MILLISECONDS = 1000;
const SLOW_TO_PARSE_REJECTIONS: HiveTypeCase[] = [
    { description: 'one long run of letters', type: 'a'.repeat(HUNDRED_KILOBYTES) },
    { description: 'an unclosed struct holding one long field name', type: `struct<${'a'.repeat(HUNDRED_KILOBYTES)}` },
    { description: 'a decimal precision of a hundred thousand digits', type: `decimal(${'9'.repeat(HUNDRED_KILOBYTES)})` },
    { description: 'a hundred thousand commas inside a struct', type: `struct<${','.repeat(HUNDRED_KILOBYTES)}>` },
    { description: 'a hundred thousand opening angle brackets', type: '<'.repeat(HUNDRED_KILOBYTES) },
    { description: 'unclosed structs that each hold a field', type: 'struct<a:int,'.repeat(HUNDRED_KILOBYTES / 13) },
    { description: 'only spaces', type: ' '.repeat(HUNDRED_KILOBYTES) },
    { description: 'only non-breaking spaces', type: '\u00a0'.repeat(HUNDRED_KILOBYTES) },
    { description: 'an invalid type behind a hundred thousand spaces', type: `${' '.repeat(HUNDRED_KILOBYTES)}array<` },
    { description: 'an invalid type behind a hundred thousand non-breaking spaces', type: `${'\u00a0'.repeat(HUNDRED_KILOBYTES)}array<` },
    { description: 'a hundred thousand struct fields with one name', type: `struct<${'a:int,'.repeat(HUNDRED_KILOBYTES / 6)}a:int>` },
    { description: 'a hundred thousand numbers in a row', type: '1 '.repeat(HUNDRED_KILOBYTES / 2) }
];
const SLOW_TO_PARSE_ACCEPTANCES: HiveTypeCase[] = [
    { description: 'a struct of five thousand distinctly named fields', type: structWithFields(5000) },
    { description: 'a struct padded with spaces around every token', type: `struct< ${Array.from({ length: 5000 }, (_field, index) => `f${index} : int`).join(' , ')} >` },
    { description: 'a hundred thousand spaces between the tokens of a decimal', type: `decimal(10${' '.repeat(HUNDRED_KILOBYTES)},${' '.repeat(HUNDRED_KILOBYTES)}2)` }
];

function millisecondsToValidate(type: string): number {
    const document = documentWithColumnType(type);
    const start = performance.now();
    validator.validate(document);

    return performance.now() - start;
}

describe('Hive column types', () => {
    describe.each(ACCEPTED_TYPE_GROUPS)('accepted $name', ({ cases }) => {
        it.each(cases)('accepts $description', ({ type }) => {
            expectAccepted(documentWithColumnType(type));
        });
    });

    describe.each(REJECTED_TYPE_GROUPS)('rejected $name', ({ cases }) => {
        it.each(cases)('rejects $description', ({ type }) => {
            expectErrorAt(documentWithColumnType(type), CSV_COLUMN_TYPE);
        });
    });

    describe.each(NESTING_BOUNDARIES)('nesting of $description', ({ typeAtDepth }) => {
        it(`accepts ${MAXIMUM_NESTING} nested levels`, () => {
            expectAccepted(documentWithColumnType(typeAtDepth(MAXIMUM_NESTING)));
        });

        it(`rejects ${MAXIMUM_NESTING + 1} nested levels`, () => {
            expectErrorAt(documentWithColumnType(typeAtDepth(MAXIMUM_NESTING + 1)), CSV_COLUMN_TYPE);
        });

        it(`rejects ${FAR_BEYOND_MAXIMUM_NESTING} nested levels`, () => {
            expectErrorAt(documentWithColumnType(typeAtDepth(FAR_BEYOND_MAXIMUM_NESTING)), CSV_COLUMN_TYPE);
        });
    });

    it(`rejects ${PATHOLOGICAL_NESTING} nested levels with an error instead of failing`, () => {
        expectErrorAt(documentWithColumnType(nestedType('array', PATHOLOGICAL_NESTING)), CSV_COLUMN_TYPE);
    });

    describe('types of a hundred kilobytes', () => {
        it.each(SLOW_TO_PARSE_REJECTIONS)('rejects $description within a second', ({ type }) => {
            expectErrorAt(documentWithColumnType(type), CSV_COLUMN_TYPE);
            expect(millisecondsToValidate(type)).toBeLessThan(ONE_SECOND_IN_MILLISECONDS);
        });

        it.each(SLOW_TO_PARSE_ACCEPTANCES)('accepts $description within a second', ({ type }) => {
            expectAccepted(documentWithColumnType(type));
            expect(millisecondsToValidate(type)).toBeLessThan(ONE_SECOND_IN_MILLISECONDS);
        });
    });

    it.each(TYPES_SHOWN_IN_QUOTES)('shows the rejected type %s in quotes', (type) => {
        expectErrorAt(documentWithColumnType(type), CSV_COLUMN_TYPE, JSON.stringify(type));
    });

    describe.each(COLUMN_TABLES)('columns of a $format table', ({ index }) => {
        it('accepts a valid type in every column', () => {
            expectAccepted(documentWithColumnTypes(index, 'string', 'decimal(10,2)', 'array<struct<a:int,b:map<string,double>>>'));
        });

        it('rejects an invalid type at the position of its column', () => {
            expect(errorsOf(documentWithColumnTypes(index, 'string', 'array<>', 'int'))).toEqual([errorAt(columnTypePointer(index, 1))]);
        });

        it('rejects an invalid type in the first column', () => {
            expect(errorsOf(documentWithColumnTypes(index, 'decimal(0)', 'int'))).toEqual([errorAt(columnTypePointer(index))]);
        });

        it('reports every column with an invalid type', () => {
            const errors = errorsOf(documentWithColumnTypes(index, 'array<>', 'int', 'decimal(0)', 'struct<>'));

            expect(errors).toHaveLength(3);
            expect(errors).toEqual(expect.arrayContaining([
                errorAt(columnTypePointer(index, 0)),
                errorAt(columnTypePointer(index, 2)),
                errorAt(columnTypePointer(index, 3))
            ]));
        });
    });

    it('reports invalid types in several tables of one document', () => {
        const document = ConfigDocument.valid()
            .set('/tables/0/columns', columnsTyped('array<>'))
            .set('/tables/1/columns', columnsTyped('string', 'decimal(0)'))
            .set('/tables/2/columns', columnsTyped('map<string>'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(columnTypePointer(0)),
            errorAt(columnTypePointer(1, 1)),
            errorAt(columnTypePointer(2))
        ]));
    });

    it('reports an invalid type together with a blank name of the same column', () => {
        const document = documentWith('/tables/1/columns', [{ name: '   ', type: 'array<>' }]);

        expect(errorsOf(document)).toEqual(expect.arrayContaining([
            errorAt('/tables/1/columns/0/name', 'blank'),
            errorAt(CSV_COLUMN_TYPE)
        ]));
    });
});
