import { ConfigValidator } from '../src';
import { ConfigDocument, JsonObject } from './support/ConfigDocument';
import { ROOT_POINTER, documentHolding, parsedJson, valueAt } from './support/DocumentPlacement';
import { errorAt, errorWithin } from './support/ValidationExpectations';

interface HostileObject {
    readonly description: string;
    readonly key: string;
    readonly valueText: string;
}

interface ItemLayout {
    readonly description: string;
    readonly build: (hostile: () => object) => object[];
}

interface UniqueItemsArray {
    readonly description: string;
    readonly pointer: string;
    readonly documentWith: (items: unknown[]) => unknown;
}

interface WrongTypedItems {
    readonly description: string;
    readonly items: unknown[];
}

const UNKNOWN_PROPERTY_ERROR = 'must NOT have additional properties';
const HOSTILE_KEYS = ['valueOf', 'toString', 'toJSON', 'constructor', 'hasOwnProperty', '__proto__'];
const HOSTILE_VALUE_TEXTS = ['null', '0', '42'];

const validator = new ConfigValidator();

function hostileObjects(): HostileObject[] {
    return HOSTILE_KEYS.flatMap((key) => HOSTILE_VALUE_TEXTS.map((valueText) => ({
        description: `${key} set to ${valueText}`,
        key,
        valueText
    })));
}

function parsedHostileObject({ key, valueText }: HostileObject): object {
    return parsedJson(`{${JSON.stringify(key)}: ${valueText}}`) as object;
}

function withReadersIn(compatibilityPointer: string): (items: unknown[]) => unknown {
    return (items) => documentHolding(compatibilityPointer, { readers: items });
}

function withItemsAt(pointer: string): (items: unknown[]) => unknown {
    return (items) => documentHolding(pointer, items);
}

function withHostileKeyAdded(pointer: string, { key, valueText }: HostileObject): unknown {
    const container = valueAt(ConfigDocument.valid().build(), pointer) as JsonObject;
    const hostileContainer = parsedJson(JSON.stringify({ ...container, [key]: parsedJson(valueText) }));

    return documentHolding(pointer, hostileContainer);
}

function expectRejection(input: unknown, expectedError: unknown = expect.any(String)): void {
    expect(() => validator.validate(input)).not.toThrow();
    expect(validator.validate(input)).toEqual({ valid: false, errors: expect.arrayContaining([expectedError]) });
}

const HOSTILE_OBJECTS = hostileObjects();

const ITEM_LAYOUTS: ItemLayout[] = [
    { description: 'after a plain object', build: (hostile) => [{}, hostile()]},
    { description: 'before a plain object', build: (hostile) => [hostile(), {}]},
    { description: 'twice', build: (hostile) => [hostile(), hostile()]}
];

const UNIQUE_ITEMS_ARRAYS: UniqueItemsArray[] = [
    { description: 'the default readers', pointer: '/defaults/compatibility/readers', documentWith: withReadersIn('/defaults/compatibility') },
    { description: 'the readers of a table', pointer: '/tables/0/compatibility/readers', documentWith: withReadersIn('/tables/0/compatibility') },
    { description: 'the events of a sink filter', pointer: '/sinks/1/filter/events', documentWith: withItemsAt('/sinks/1/filter/events') },
    { description: 'the origins of a sink filter', pointer: '/sinks/1/filter/origins', documentWith: withItemsAt('/sinks/1/filter/origins') },
    { description: 'the modes of a sink filter', pointer: '/sinks/1/filter/modes', documentWith: withItemsAt('/sinks/1/filter/modes') }
];

const WRONG_TYPED_ITEMS: WrongTypedItems[] = [
    { description: 'numbers', items: [1, 1]},
    { description: 'booleans', items: [true, true]},
    { description: 'nulls', items: [null, null]},
    { description: 'empty arrays', items: [[], []]},
    { description: 'equal empty objects', items: [{}, {}]}
];

const OBJECT_POSITIONS = [
    ROOT_POINTER,
    '/defaults',
    '/defaults/evolution/overrides',
    '/tables/0',
    '/tables/0/format',
    '/tables/1/columns/0',
    '/sinks/1/filter'
];

const ENUM_POSITIONS = [
    '/defaults/mode',
    '/defaults/evolution/preset',
    '/defaults/integrity',
    '/tables/2/format/compression',
    '/tables/0/format/type',
    '/sinks/1/type',
    '/sinks/1/filter/events/0',
    '/sinks/1/filter/modes/0'
];

const POSITIONS_FOR_ADDED_KEYS = [
    ROOT_POINTER,
    '/defaults',
    '/defaults/evolution/overrides',
    '/tables/0',
    '/tables/0/format',
    '/sinks/1',
    '/sinks/1/filter'
];

describe.each(UNIQUE_ITEMS_ARRAYS)('a hostile object among $description', ({ pointer, documentWith }) => {
    describe.each(ITEM_LAYOUTS)('placed $description', ({ build }) => {
        it.each(HOSTILE_OBJECTS)('is rejected without throwing for $description', (hostile) => {
            const input = documentWith(build(() => parsedHostileObject(hostile)));

            expectRejection(input, errorWithin(pointer));
        });
    });

    it.each(WRONG_TYPED_ITEMS)('is rejected for items that are $description', ({ items }) => {
        expectRejection(documentWith(items), errorWithin(pointer));
    });
});

describe.each(OBJECT_POSITIONS)('a hostile object in place of the object at %s', (pointer) => {
    it.each(HOSTILE_OBJECTS)('is rejected without throwing for $description', (hostile) => {
        expectRejection(documentHolding(pointer, parsedHostileObject(hostile)));
    });
});

describe.each(ENUM_POSITIONS)('a hostile object in place of the value at %s', (pointer) => {
    it.each(HOSTILE_OBJECTS)('is rejected without throwing for $description', (hostile) => {
        expectRejection(documentHolding(pointer, parsedHostileObject(hostile)));
    });
});

describe.each(POSITIONS_FOR_ADDED_KEYS)('a hostile key added to the object at %s', (pointer) => {
    it.each(HOSTILE_OBJECTS)('is reported as an unknown property for $description', (hostile) => {
        const input = withHostileKeyAdded(pointer, hostile);

        expectRejection(input, errorAt(pointer, UNKNOWN_PROPERTY_ERROR, JSON.stringify(hostile.key)));
    });
});
