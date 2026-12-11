import { ConfigValidator } from '../src';
import { ConfigDocument, JsonObject, JsonValue, documentWith, documentWithout } from './support/ConfigDocument';
import { ERROR_FORMAT, errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

const EMPTY_ARRAY: unknown[] = [];

const LINE_BREAK = /[\n\r\u2028\u2029]/;

const PLACEHOLDER_TEXT = /undefined|\[object Object\]|NaN/;

const OWN_PROTOTYPE_KEY = '"__proto__":{"unexpected":true}';

function asJson(value: object): JsonValue {
    return value as unknown as JsonValue;
}

function withoutPrototypes(document: JsonObject): unknown {
    return JSON.parse(JSON.stringify(document), (_key: string, value: unknown) =>
        typeof value === 'object' && value !== null && !Array.isArray(value) ? Object.assign(Object.create(null), value) : value
    );
}

function withOwnPrototypeKeyAfter(opening: string): unknown {
    const serialized = JSON.stringify(ConfigDocument.valid().build());

    return JSON.parse(serialized.replace(opening, `${opening}${OWN_PROTOTYPE_KEY},`));
}

function minimalDocument(): JsonObject {
    return {
        version: 1,
        deployment: 'example-prod',
        defaults: { database: 'example_lake' },
        tables: [
            {
                name: 'inventory',
                location: 's3://example-lake/lake/inventory/',
                format: { type: 'parquet' }
            },
            {
                name: 'rates',
                location: 's3://example-lake/lake/rates/',
                format: { type: 'csv' },
                columns: [{ name: 'comp_cd', type: 'string' }]
            },
            {
                name: 'customers',
                location: 's3://example-lake/lake/customers/',
                format: { type: 'json' }
            }
        ]
    };
}

function documentWithSchemaProblems(): JsonObject {
    return ConfigDocument.valid()
        .set('/version', 2)
        .set('/deployment', 'Example_Prod')
        .remove('/defaults/database')
        .set('/tables/0/name', 'Inventory')
        .set('/tables/1/format/delimiter', ',,')
        .set('/sinks/0/busName', 'crawlio-events')
        .build();
}

function documentWithSemanticViolations(): JsonObject {
    return ConfigDocument.valid()
        .set('/tables/0/mode', 'shadow')
        .set('/tables/1/location', 's3://example-lake/lake/inventory/')
        .set('/tables/2/name', 'inventory')
        .build();
}

const INVALID_DOCUMENTS = [
    { description: 'an unexpected property', input: documentWith('/unexpectedProperty', true) },
    { description: 'a value outside an enumeration', input: documentWith('/tables/0/mode', 'passive') },
    { description: 'a wrong constant', input: documentWith('/version', 2) },
    { description: 'an unknown discriminator value', input: documentWith('/tables/0/format', { type: 'avro' }) },
    { description: 'a missing discriminator', input: documentWith('/sinks/0', { busName: 'crawlio-events' }) },
    { description: 'a non-string discriminator', input: documentWith('/tables/0/format', { type: 5 }) },
    { description: 'a missing required property', input: documentWithout('/tables/0/location') },
    { description: 'a wrong type', input: documentWith('/tables/0/name', 5) },
    { description: 'a pattern mismatch', input: documentWith('/deployment', 'Example_Prod') },
    { description: 'an empty list', input: documentWith('/tables', []) },
    { description: 'duplicate list items', input: documentWith('/sinks/1/filter/events', ['SchemaChanged', 'SchemaChanged']) },
    { description: 'a number below its minimum', input: documentWith('/defaults/removalGraceSeconds', -1) },
    { description: 'a csv table without columns', input: documentWithout('/tables/1/columns') },
    { description: 'every semantic rule', input: documentWithSemanticViolations() },
    { description: 'every schema rule', input: documentWithSchemaProblems() },
    { description: 'a document that is a string', input: 'crawlio' }
];

describe('ConfigValidator', () => {
    describe('a valid document', () => {
        it('is returned unchanged as the config', () => {
            const document = ConfigDocument.valid().build();

            expectAccepted(document);
        });

        it('is returned without injected defaults', () => {
            const document = minimalDocument();

            expectAccepted(document);
        });

        it('is accepted by a validator that rejected other documents before', () => {
            const validator = new ConfigValidator();
            validator.validate(documentWithSchemaProblems());
            validator.validate(documentWithSemanticViolations());
            const document = ConfigDocument.valid().build();

            const result = validator.validate(document);

            expect(result).toStrictEqual({ valid: true, config: document });
        });
    });

    describe('input immutability', () => {
        it.each([
            { description: 'a valid document', document: ConfigDocument.valid().build() },
            { description: 'a minimal document', document: minimalDocument() },
            { description: 'a document with schema problems', document: documentWithSchemaProblems() },
            { description: 'a document with semantic violations', document: documentWithSemanticViolations() }
        ])('does not modify $description', ({ document }) => {
            const copyBeforeValidation = structuredClone(document);

            new ConfigValidator().validate(document);

            expect(document).toStrictEqual(copyBeforeValidation);
        });
    });

    describe('input that is not an object', () => {
        it.each([
            { description: 'null', input: null },
            { description: 'undefined', input: undefined },
            { description: 'an array', input: EMPTY_ARRAY },
            { description: 'a string', input: 'crawlio' },
            { description: 'a number', input: 42 },
            { description: 'a boolean', input: true }
        ])('rejects $description at the root', ({ input }) => {
            expectErrorAt(input, '/');
        });
    });

    describe('input that is not a plain object', () => {
        const document = ConfigDocument.valid().build();

        it.each([
            { description: 'a Map', input: new Map() },
            { description: 'a Map built from the document entries', input: new Map(Object.entries(document)) },
            { description: 'a Date', input: new Date() },
            { description: 'a Date carrying the document properties', input: Object.assign(new Date(), document) },
            { description: 'an object inheriting the document properties', input: Object.create(document) }
        ])('rejects $description at the root', ({ input }) => {
            expectErrorAt(input, '/');
        });

        it.each([
            { description: 'a Date as the default evolution policy', pointer: '/defaults/evolution', value: asJson(new Date()) },
            { description: 'a Map as the inspection limits of a table', pointer: '/tables/0/inspection', value: asJson(new Map()) },
            { description: 'a Date as the filter of a sink', pointer: '/sinks/0/filter', value: asJson(new Date()) }
        ])('rejects $description', ({ pointer, value }) => {
            const input = documentWith(pointer, value);

            expectErrorAt(input, pointer);
        });

        it('accepts a document whose objects have no prototype', () => {
            const input = withoutPrototypes(document);

            const result = new ConfigValidator().validate(input);

            expect(result.valid).toBe(true);
        });
    });

    describe('input with an own __proto__ key', () => {
        it.each([
            { description: 'at the root', opening: '{', pointer: '/' },
            { description: 'in defaults', opening: '"defaults":{', pointer: '/defaults' },
            { description: 'in a table', opening: '"tables":[{', pointer: '/tables/0' },
            { description: 'in a table format', opening: '"format":{', pointer: '/tables/0/format' },
            { description: 'in a sink', opening: '"sinks":[{', pointer: '/sinks/0' }
        ])('rejects it $description', ({ opening, pointer }) => {
            const input = withOwnPrototypeKeyAfter(opening);

            expectErrorAt(input, pointer, '__proto__');
        });
    });

    describe('a validator reused across documents', () => {
        it('gives every document the result a new validator gives it', () => {
            const documents = [
                ConfigDocument.valid().build(),
                documentWithSchemaProblems(),
                documentWithSemanticViolations(),
                minimalDocument(),
                documentWithSchemaProblems(),
                'crawlio',
                ConfigDocument.valid().build()
            ];
            const sharedValidator = new ConfigValidator();

            const sharedResults = documents.map((document) => sharedValidator.validate(document));

            expect(sharedResults).toStrictEqual(documents.map((document) => new ConfigValidator().validate(document)));
        });
    });

    describe('the result for an invalid document', () => {
        it('carries errors and no config', () => {
            const result = new ConfigValidator().validate(documentWith('/version', 2));

            expect(result).toStrictEqual({ valid: false, errors: expect.arrayContaining([errorAt('/version')]) });
        });

        it('does not carry problems over from earlier documents', () => {
            const validator = new ConfigValidator();
            validator.validate(documentWith('/version', 2));

            const result = validator.validate(documentWith('/deployment', 'Example_Prod'));

            expect(result).toStrictEqual({
                valid: false,
                errors: [errorAt('/deployment')]
            });
        });
    });

    describe('error messages', () => {
        it.each([
            { description: 'schema problems', input: documentWithSchemaProblems() },
            { description: 'semantic violations', input: documentWithSemanticViolations() },
            { description: 'a document that is not an object', input: 'crawlio' }
        ])('start with a JSON pointer, a colon and a message for $description', ({ input }) => {
            const errors = errorsOf(input);

            const malformedErrors = errors.filter((error) => !ERROR_FORMAT.test(error));

            expect(errors.length).toBeGreaterThan(0);
            expect(malformedErrors).toEqual([]);
        });

        it('write the root pointer as a single slash', () => {
            expectErrorAt(documentWithout('/version'), '/', 'version');
        });

        it.each(INVALID_DOCUMENTS)('stay on one line for $description', ({ input }) => {
            const errors = errorsOf(input);

            expect(errors.filter((error) => LINE_BREAK.test(error))).toEqual([]);
        });

        it.each(INVALID_DOCUMENTS)('hold no placeholder text for $description', ({ input }) => {
            const errors = errorsOf(input);

            expect(errors.filter((error) => PLACEHOLDER_TEXT.test(error))).toEqual([]);
        });

        it.each([
            { description: 'an unknown table format type', document: documentWith('/tables/0/format', { type: 'av\nro' }), offendingText: 'av' },
            { description: 'an unknown sink type', document: documentWith('/sinks/0', { type: 'web\r\nhook' }), offendingText: 'web' },
            { description: 'an unexpected property name', document: documentWith('/tables/0/unexpected\u2028property', true), offendingText: 'unexpected' }
        ])('keep the offending value of $description on one line', ({ document, offendingText }) => {
            const errors = errorsOf(document);

            expect(errors).toHaveLength(1);
            expect(errors[0]).not.toMatch(LINE_BREAK);
            expect(errors[0]).toContain(offendingText);
        });
    });

    describe('reporting a single problem', () => {
        it.each([
            { description: 'an unknown table format type', document: documentWith('/tables/0/format', { type: 'avro' }), fragments: ['type', 'avro'], pointer: '/tables/0/format' },
            { description: 'an unknown sink type', document: documentWith('/sinks/0', { type: 'webhook', url: 'https://example.invalid/hook' }), fragments: ['type', 'webhook'], pointer: '/sinks/0' },
            { description: 'a table format without a type', document: documentWith('/tables/0/format', {}), fragments: ['type'], pointer: '/tables/0/format' },
            { description: 'a table format with a numeric type', document: documentWith('/tables/0/format', { type: 5 }), fragments: ['type'], pointer: '/tables/0/format' },
            { description: 'a sink without a type', document: documentWith('/sinks/0', { busName: 'crawlio-events' }), fragments: ['type'], pointer: '/sinks/0' },
            { description: 'a sink with a numeric type', document: documentWith('/sinks/0', { type: 5 }), fragments: ['type'], pointer: '/sinks/0' },
            { description: 'a two character csv delimiter', document: documentWith('/tables/1/format/delimiter', ',,'), fragments: [], pointer: '/tables/1/format/delimiter' },
            { description: 'zstd json compression', document: documentWith('/tables/2/format/compression', 'zstd'), fragments: [], pointer: '/tables/2/format/compression' },
            { description: 'compression on a parquet format', document: documentWith('/tables/0/format', { type: 'parquet', compression: 'gzip' }), fragments: ['compression'], pointer: '/tables/0/format' },
            { description: 'a bus name on a log sink', document: documentWith('/sinks/0/busName', 'crawlio-events'), fragments: ['busName'], pointer: '/sinks/0' },
            { description: 'an eventbridge sink without a bus name', document: documentWithout('/sinks/1/busName'), fragments: ['busName'], pointer: '/sinks/1' },
            { description: 'a csv table without columns', document: documentWithout('/tables/1/columns'), fragments: ['columns'], pointer: '/tables/1' },
            { description: 'an unknown event type in a sink filter', document: documentWith('/sinks/1/filter/events', ['PartitionExploded']), fragments: [], pointer: '/sinks/1/filter/events/0' }
        ])('reports $description once and nothing else', ({ document, fragments, pointer }) => {
            expect(errorsOf(document)).toEqual([errorAt(pointer, ...fragments)]);
        });
    });

    describe('reporting several problems', () => {
        it('reports every schema problem in one result', () => {
            const document = documentWithSchemaProblems();

            expectErrorAt(document, '/version');
            expectErrorAt(document, '/deployment');
            expectErrorAt(document, '/defaults', 'database');
            expectErrorAt(document, '/tables/0/name');
            expectErrorAt(document, '/tables/1/format/delimiter');
            expectErrorAt(document, '/sinks/0', 'busName');
        });

        it('reports every missing required property of an empty document', () => {
            const document = {};

            expectErrorAt(document, '/', 'version');
            expectErrorAt(document, '/', 'deployment');
            expectErrorAt(document, '/', 'defaults');
            expectErrorAt(document, '/', 'tables');
        });

        it('reports every semantic violation in one result', () => {
            const document = documentWithSemanticViolations();

            expectErrorAt(document, '/tables/0/database', 'shadow');
            expectErrorAt(document, '/tables/1/location', 'overlap', '/tables/0/location');
            expectErrorAt(document, '/tables/2/name', 'duplicate');
        });

        it('leaves semantic rules unchecked while the schema is violated', () => {
            const document = ConfigDocument.valid()
                .set('/version', 2)
                .set('/tables/2/name', 'inventory')
                .build();

            const errors = errorsOf(document);

            expect(errors).toEqual(expect.arrayContaining([errorAt('/version')]));
            expect(errors).not.toEqual(expect.arrayContaining([errorAt('/tables/2/name', 'duplicate')]));
        });
    });
});
