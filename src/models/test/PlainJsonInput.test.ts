import { ConfigValidator } from '../src';
import { ConfigDocument, JsonObject, JsonValue, documentWith } from './support/ConfigDocument';
import { ROOT_POINTER, documentHolding, documentReplacing, parsedJson } from './support/DocumentPlacement';
import { parquetTable, partitionKeysNamed } from './support/TableDocuments';
import { errorAt, errorsOf, expectAccepted } from './support/ValidationExpectations';

interface TableListBuilder {
    readonly description: string;
    readonly build: (elements: JsonObject[]) => unknown[];
}

interface BrokenObject {
    readonly description: string;
    readonly build: () => object;
}

interface GetterBehaviour {
    readonly description: string;
    readonly read: () => unknown;
}

interface ObjectPlacement {
    readonly description: string;
    readonly pointer: string;
}

interface HiddenProperty {
    readonly description: string;
    readonly descriptor: PropertyDescriptor;
}

const NOT_PLAIN_ARRAY = 'must be a plain JSON array';
const NOT_PLAIN_OBJECT = 'must be a plain JSON object';
const UNKNOWN_PROPERTY_ERROR = 'must NOT have additional properties';
const BUCKET_ERROR_MARKER = 'invalid S3 bucket name';
const TABLES_POINTER = '/tables';
const DEFAULT_PARTITION_KEYS_POINTER = '/defaults/partitionKeys';
const INVENTORY_LOCATION = 's3://example-lake/lake/inventory/';
const CUSTOMERS_LOCATION = 's3://example-lake/lake/customers/';
const REPLACED_ARRAY_METHODS = ['flatMap', 'map', 'forEach', 'filter'];
const MARKER_SYMBOL = Symbol('marker');

const validator = new ConfigValidator();

function tableList(): JsonObject[] {
    return [parquetTable('inventory', INVENTORY_LOCATION), parquetTable('customers', CUSTOMERS_LOCATION)];
}

function documentWithTableList(tables: unknown): unknown {
    return { ...ConfigDocument.valid().build(), tables };
}

function asJson(value: unknown): JsonValue {
    return value as JsonValue;
}

function afterJsonRoundTrip(document: JsonObject): unknown {
    return parsedJson(JSON.stringify(document));
}

function withOwnProperty(elements: JsonObject[], key: string | symbol, value: unknown): unknown[] {
    return Object.assign(elements, { [key]: value });
}

function withHiddenProperty(elements: JsonObject[], key: string): unknown[] {
    return Object.defineProperty(elements, key, { value: null, enumerable: false });
}

function withHiddenElementAt(elements: JsonObject[], index: number): unknown[] {
    return Object.defineProperty(elements, index, { value: elements[index], enumerable: false });
}

function withHoleAt(elements: JsonObject[], index: number): unknown[] {
    Reflect.deleteProperty(elements, index);

    return elements;
}

function withTrailingHole(elements: JsonObject[]): unknown[] {
    const extended = [...elements];
    extended.length += 1;

    return extended;
}

function withGetterAt(elements: JsonObject[], index: number, getter: () => unknown): unknown[] {
    return Object.defineProperty(elements, index, { get: getter, enumerable: true, configurable: true });
}

function withSetterAt(elements: JsonObject[], index: number, setter: (value: unknown) => void): unknown[] {
    return Object.defineProperty(elements, index, { set: setter, enumerable: true, configurable: true });
}

function objectWithGetter(getter: () => unknown): object {
    return Object.defineProperty({}, 'notes', { get: getter, enumerable: true });
}

function arrayHoldingItself(): unknown[] {
    const array: unknown[] = [];
    Object.defineProperty(array, 0, { value: array });

    return array;
}

function objectHoldingItself(): object {
    const object = {};
    Object.defineProperty(object, 'self', { value: object });

    return object;
}

function parentArrayWithChildHoldingParent(): unknown[] {
    const parent: unknown[] = [];
    const child: unknown[] = [];
    parent.push(child);
    Object.defineProperty(child, 0, { value: parent });

    return parent;
}

function withHiddenDataProperty(descriptor: PropertyDescriptor): (object: unknown) => unknown {
    return (object) => Object.defineProperty(object, 'hidden', descriptor);
}

const GETTER_BEHAVIOURS: GetterBehaviour[] = [
    { description: 'returns a table', read: () => parquetTable('inventory', INVENTORY_LOCATION) },
    {
        description: 'throws',
        read: () => {
            throw new Error('the getter ran');
        }
    }
];

const BROKEN_TABLE_LISTS: TableListBuilder[] = [
    ...REPLACED_ARRAY_METHODS.map((method): TableListBuilder => ({
        description: `${method} set to null`,
        build: (elements) => withOwnProperty(elements, method, null)
    })),
    { description: 'Symbol.iterator set to null', build: (elements) => withOwnProperty(elements, Symbol.iterator, null) },
    { description: 'an extra string property', build: (elements) => withOwnProperty(elements, 'extra', true) },
    { description: 'an extra property that is not enumerable', build: (elements) => withHiddenProperty(elements, 'hidden') },
    { description: 'a key that only looks like an index', build: (elements) => withOwnProperty(elements, '01', true) },
    { description: 'a symbol key', build: (elements) => withOwnProperty(elements, MARKER_SYMBOL, true) },
    { description: 'a hole before the last element', build: (elements) => withHoleAt(elements, 0) },
    { description: 'a hole after the last element', build: withTrailingHole },
    { description: 'nothing but holes', build: (elements) => new Array<JsonObject>(elements.length) }
];

const BROKEN_OBJECTS: BrokenObject[] = [
    { description: 'a symbol key', build: () => ({ [MARKER_SYMBOL]: true }) },
    { description: 'a symbol key that is not enumerable', build: () => Object.defineProperty({}, MARKER_SYMBOL, { value: true, enumerable: false }) },
    { description: 'a setter without a getter', build: () => Object.defineProperty({}, 'notes', { set: jest.fn(), enumerable: true }) },
    { description: 'a getter that is not enumerable', build: () => Object.defineProperty({}, 'notes', { get: jest.fn(), enumerable: false }) }
];

const OBJECT_PLACEMENTS: ObjectPlacement[] = [
    { description: 'at the root', pointer: ROOT_POINTER },
    { description: 'in the defaults', pointer: '/defaults' },
    { description: 'as a table', pointer: '/tables/0' }
];


const ARRAY_PLACEMENTS = [TABLES_POINTER, '/tables/1/columns', '/defaults/partitionKeys', '/sinks/1/filter/events', '/notes'];

const HIDDEN_PROPERTY_DESCRIPTORS: HiddenProperty[] = [
    { description: 'a number with the default attributes', descriptor: { value: 1 }},
    { description: 'null that is writable and configurable', descriptor: { value: null, writable: true, configurable: true }},
    { description: 'a nested object', descriptor: { value: { nested: []}, enumerable: false }}
];

const WELL_FORMED_LIST_BUILDERS: TableListBuilder[] = [
    { description: 'Array.from', build: (elements) => Array.from(elements) },
    { description: 'map', build: (elements) => elements.map((element) => ({ ...element })) },
    { description: 'spread', build: (elements) => [...elements]},
    { description: 'structuredClone', build: (elements) => structuredClone(elements) },
    { description: 'JSON.parse', build: (elements) => parsedJson(JSON.stringify(elements)) as unknown[] }
];

function plainArrayRejection(pointer: string): unknown {
    return { valid: false, errors: [errorAt(pointer, NOT_PLAIN_ARRAY)]};
}

function plainObjectRejection(pointer: string): unknown {
    return { valid: false, errors: [errorAt(pointer, NOT_PLAIN_OBJECT)]};
}

describe('a table list that is not a plain JSON array', () => {
    it.each(BROKEN_TABLE_LISTS)('is rejected for $description', ({ build }) => {
        const document = documentWithTableList(build(tableList()));

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection(TABLES_POINTER));
    });

    it.each(GETTER_BEHAVIOURS)('is rejected without calling an element getter that $description', ({ read }) => {
        const getter = jest.fn(read);
        const document = documentWithTableList(withGetterAt(tableList(), 0, getter));

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection(TABLES_POINTER));
        expect(getter).not.toHaveBeenCalled();
    });

    it('is rejected for an element that is a setter without a getter', () => {
        const setter = jest.fn();
        const document = documentWithTableList(withSetterAt(tableList(), 1, setter));

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection(TABLES_POINTER));
    });
});

describe('an array with an extra property', () => {
    it.each(ARRAY_PLACEMENTS)('is reported at %s', (pointer) => {
        const array = Object.assign([], { extra: true });
        const document = documentWith(pointer, asJson(array));

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection(pointer));
    });

    it('is reported at the root', () => {
        const array = Object.assign([], { extra: true });

        expect(validator.validate(array)).toStrictEqual(plainArrayRejection(ROOT_POINTER));
    });
});

describe('an array with an element that is a non-enumerable data property', () => {
    it('is reported for the table list', () => {
        const document = documentWithTableList(withHiddenElementAt(tableList(), 0));

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection(TABLES_POINTER));
    });

    it('is reported for an array in the defaults', () => {
        const partitionKeys = withHiddenElementAt(partitionKeysNamed('arrivalyear', 'arrivalmonth'), 0);
        const document = documentHolding(DEFAULT_PARTITION_KEYS_POINTER, partitionKeys);

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection(DEFAULT_PARTITION_KEYS_POINTER));
    });
});

describe('a table entry that is an array holding a location', () => {
    const entry = Object.assign([], { location: 's3://BAD/' });

    it('is reported as an array alone', () => {
        const document = documentWith(TABLES_POINTER, [parquetTable('inventory', INVENTORY_LOCATION), asJson(entry)]);

        expect(validator.validate(document)).toStrictEqual(plainArrayRejection('/tables/1'));
    });

    it('is reported without a bucket error', () => {
        const document = documentWith(TABLES_POINTER, [asJson(entry)]);

        const errors = errorsOf(document);

        expect(errors.filter((error) => error.includes(BUCKET_ERROR_MARKER))).toEqual([]);
    });
});

describe.each(OBJECT_PLACEMENTS)('an object $description', ({ pointer }) => {
    it.each(BROKEN_OBJECTS)('is rejected for $description', ({ build }) => {
        const input = documentHolding(pointer, build());

        expect(validator.validate(input)).toStrictEqual(plainObjectRejection(pointer));
    });

    it.each(GETTER_BEHAVIOURS)('is rejected without calling a getter that $description', ({ read }) => {
        const getter = jest.fn(read);
        const input = documentHolding(pointer, objectWithGetter(getter));

        expect(validator.validate(input)).toStrictEqual(plainObjectRejection(pointer));
        expect(getter).not.toHaveBeenCalled();
    });
});

describe('arrays that are plain JSON', () => {
    it('are accepted in a document that went through JSON.parse', () => {
        const input = afterJsonRoundTrip(ConfigDocument.valid().build());

        expectAccepted(input);
    });

    it('are accepted when empty', () => {
        const input = afterJsonRoundTrip(documentWith('/tables/0/exclude', []));

        expectAccepted(input);
    });

    it.each(WELL_FORMED_LIST_BUILDERS)('are accepted when the table list is built with $description', ({ build }) => {
        const document = documentWithTableList(build(tableList()));

        expectAccepted(document);
    });

    it('draw no plain JSON problem when empty and nested', () => {
        const notes = parsedJson('[[], [[1, "two"]], [{"deep": []}]]');
        const document = { ...ConfigDocument.valid().build(), notes };

        expect(errorsOf(document)).toEqual([errorAt(ROOT_POINTER, UNKNOWN_PROPERTY_ERROR)]);
    });
});

describe.each(OBJECT_PLACEMENTS)('an object $description with a data property that is not enumerable', ({ pointer }) => {
    it.each(HIDDEN_PROPERTY_DESCRIPTORS)('is reported once at the object when the property holds $description', ({ descriptor }) => {
        const input = documentReplacing(ConfigDocument.valid().build(), pointer, withHiddenDataProperty(descriptor));

        expect(validator.validate(input)).toStrictEqual(plainObjectRejection(pointer));
    });
});

describe('an array that holds itself through an element that is not enumerable', () => {
    it.each([ROOT_POINTER, ...ARRAY_PLACEMENTS])('is reported once as a plain JSON array at %s', (pointer) => {
        const input = documentHolding(pointer, arrayHoldingItself());

        expect(validator.validate(input)).toStrictEqual({ valid: false, errors: [`${pointer}: ${NOT_PLAIN_ARRAY}`]});
    });
});

describe('an object that holds itself through a key that is not enumerable', () => {
    it.each(OBJECT_PLACEMENTS)('is reported once as a plain JSON object $description', ({ pointer }) => {
        const input = documentHolding(pointer, objectHoldingItself());

        expect(validator.validate(input)).toStrictEqual({ valid: false, errors: [`${pointer}: ${NOT_PLAIN_OBJECT}`]});
    });
});

describe('a plain array holding a child that holds the array back through an element that is not enumerable', () => {
    it('is reported once at the child', () => {
        const input = documentWithTableList(parentArrayWithChildHoldingParent());

        expect(validator.validate(input)).toStrictEqual({ valid: false, errors: [`${TABLES_POINTER}/0: ${NOT_PLAIN_ARRAY}`]});
    });
});
