import { ConfigValidator } from '../src';
import { ConfigDocument, JsonObject, JsonValue, documentWith } from './support/ConfigDocument';
import { errorsOf, expectErrorAt } from './support/ValidationExpectations';

type Wrapper = (child: JsonValue, stepAboveLeaf: number) => JsonValue;

interface ChainShape {
    readonly description: string;
    readonly chainOf: (steps: number, leaf: JsonValue) => JsonValue;
}

interface Placement {
    readonly description: string;
    readonly pointer: string;
    readonly depthOfPlacedValue: number;
}

interface LeafUnderTest {
    readonly description: string;
    readonly leaf: JsonValue;
}

interface PlainCycle {
    readonly description: string;
    readonly build: () => unknown;
}

const MAX_NESTING_DEPTH = 64;
const DEEPEST_ACCEPTED_DEPTH = MAX_NESTING_DEPTH - 1;
const SHALLOWEST_REJECTED_DEPTH = MAX_NESTING_DEPTH;
const NESTING_ERROR = `/: nested deeper than ${MAX_NESTING_DEPTH} levels`;
const NESTING_ERROR_FRAGMENT = 'nested deeper';
const PATHOLOGICAL_DEPTH = 100000;
const CHILD_KEY = 'child';
const TEXT_LEAF = 'leaf';
const UNKNOWN_PROPERTY_ERROR = 'must NOT have additional properties';

const validator = new ConfigValidator();

function nestedArrays(steps: number, leaf: JsonValue): JsonValue {
    return wrapped(steps, leaf, (child) => [child]);
}

function nestedObjects(steps: number, leaf: JsonValue): JsonValue {
    return wrapped(steps, leaf, (child) => ({ [CHILD_KEY]: child }));
}

function alternatingArraysAndObjects(steps: number, leaf: JsonValue): JsonValue {
    return wrapped(steps, leaf, (child, stepAboveLeaf) => (stepAboveLeaf % 2 === 0 ? [child] : { [CHILD_KEY]: child }));
}

function wrapped(steps: number, leaf: JsonValue, wrapper: Wrapper): JsonValue {
    let value = leaf;
    for (let stepAboveLeaf = 0; stepAboveLeaf < steps; stepAboveLeaf += 1) {
        value = wrapper(value, stepAboveLeaf);
    }

    return value;
}

function arrayHoldingItself(): unknown[] {
    const array: unknown[] = [];
    array.push(array);

    return array;
}

function objectHoldingItself(): Record<string, unknown> {
    const object: Record<string, unknown> = {};
    object[CHILD_KEY] = object;

    return object;
}

function arraysHoldingEachOther(): unknown[] {
    const first: unknown[] = [];
    const second: unknown[] = [first];
    first.push(second);

    return first;
}

function arrayAndObjectHoldingEachOther(): unknown[] {
    const array: unknown[] = [];
    array.push({ [CHILD_KEY]: array });

    return array;
}

const CYCLES: PlainCycle[] = [
    { description: 'an array holds itself', build: arrayHoldingItself },
    { description: 'an object holds itself', build: objectHoldingItself },
    { description: 'two arrays hold each other', build: arraysHoldingEachOther },
    { description: 'an array holds an object that holds the array', build: arrayAndObjectHoldingEachOther }
];

const ARRAYS: ChainShape = { description: 'arrays only', chainOf: nestedArrays };
const OBJECTS: ChainShape = { description: 'objects only', chainOf: nestedObjects };
const ALTERNATING: ChainShape = { description: 'arrays and objects alternating', chainOf: alternatingArraysAndObjects };

const CHAIN_SHAPES: ChainShape[] = [ARRAYS, OBJECTS, ALTERNATING];

const ROOT_PLACEMENT: Placement = { description: 'under the root', pointer: '/notes', depthOfPlacedValue: 1 };

const PLACEMENTS: Placement[] = [
    ROOT_PLACEMENT,
    { description: 'in the defaults', pointer: '/defaults/notes', depthOfPlacedValue: 2 },
    { description: 'in the first table', pointer: '/tables/0/notes', depthOfPlacedValue: 3 },
    { description: 'in the last table', pointer: '/tables/2/notes', depthOfPlacedValue: 3 },
    { description: 'in a sink filter', pointer: '/sinks/1/filter/notes', depthOfPlacedValue: 4 }
];

const LEAVES: LeafUnderTest[] = [
    { description: 'a string', leaf: TEXT_LEAF },
    { description: 'a number', leaf: 7 },
    { description: 'true', leaf: true },
    { description: 'null', leaf: null },
    { description: 'an empty array', leaf: []},
    { description: 'an empty object', leaf: {}}
];

const DEPTHS_BEYOND_THE_LIMIT = [MAX_NESTING_DEPTH + 1, 2 * MAX_NESTING_DEPTH, 1000];

function documentWithLeafAt(placement: Placement, depth: number, shape: ChainShape, leaf: JsonValue): JsonObject {
    const stepsBelowPlacedValue = depth - placement.depthOfPlacedValue;

    return documentWith(placement.pointer, shape.chainOf(stepsBelowPlacedValue, leaf));
}

function documentWithNotes(notes: JsonValue): JsonObject {
    return { ...ConfigDocument.valid().build(), notes };
}

function nestingErrorsOf(document: JsonObject): readonly string[] {
    const result = validator.validate(document);

    return result.valid ? [] : result.errors.filter((error) => error.includes(NESTING_ERROR_FRAGMENT));
}

describe.each(PLACEMENTS)('a value nested $description', (placement) => {
    it.each(CHAIN_SHAPES)(`rejects a leaf at step ${SHALLOWEST_REJECTED_DEPTH} reached through $description`, (shape) => {
        const document = documentWithLeafAt(placement, SHALLOWEST_REJECTED_DEPTH, shape, TEXT_LEAF);

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });

    it.each(CHAIN_SHAPES)(`reports no nesting problem for a leaf at step ${DEEPEST_ACCEPTED_DEPTH} reached through $description`, (shape) => {
        const document = documentWithLeafAt(placement, DEEPEST_ACCEPTED_DEPTH, shape, TEXT_LEAF);

        expect(nestingErrorsOf(document)).toEqual([]);
    });

    it.each(LEAVES)(`rejects $description at step ${SHALLOWEST_REJECTED_DEPTH}`, ({ leaf }) => {
        const document = documentWithLeafAt(placement, SHALLOWEST_REJECTED_DEPTH, ARRAYS, leaf);

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });

    it.each(LEAVES)(`reports no nesting problem for $description at step ${DEEPEST_ACCEPTED_DEPTH}`, ({ leaf }) => {
        const document = documentWithLeafAt(placement, DEEPEST_ACCEPTED_DEPTH, ARRAYS, leaf);

        expect(nestingErrorsOf(document)).toEqual([]);
    });
});

describe('a document nested exactly at the limit', () => {
    it(`still reports its other problems when the deepest value is at step ${DEEPEST_ACCEPTED_DEPTH}`, () => {
        const document = documentWithLeafAt(ROOT_PLACEMENT, DEEPEST_ACCEPTED_DEPTH, ARRAYS, TEXT_LEAF);

        expectErrorAt(document, '/', UNKNOWN_PROPERTY_ERROR);
    });

    it(`reports only the nesting problem when the deepest value is at step ${SHALLOWEST_REJECTED_DEPTH}`, () => {
        const deepNotes = nestedArrays(SHALLOWEST_REJECTED_DEPTH - ROOT_PLACEMENT.depthOfPlacedValue, TEXT_LEAF);
        const document = ConfigDocument.valid()
            .set('/version', 'one')
            .set('/tables/0/location', 'Example-Lake')
            .set(ROOT_PLACEMENT.pointer, deepNotes)
            .build();

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });
});

describe('a document with several branches', () => {
    const DEPTH_OF_NOTES_CHILD = ROOT_PLACEMENT.depthOfPlacedValue + 1;

    it('rejects a deep branch that follows shallow array elements', () => {
        const deepElement = nestedArrays(SHALLOWEST_REJECTED_DEPTH - DEPTH_OF_NOTES_CHILD, TEXT_LEAF);
        const document = documentWithNotes([[], TEXT_LEAF, {}, deepElement]);

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });

    it('rejects a deep branch that follows shallow object members', () => {
        const deepMember = nestedObjects(SHALLOWEST_REJECTED_DEPTH - DEPTH_OF_NOTES_CHILD, TEXT_LEAF);
        const document = documentWithNotes({ shallow: TEXT_LEAF, empty: {}, deep: deepMember });

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });

    it(`reports no nesting problem when every branch ends at step ${DEEPEST_ACCEPTED_DEPTH}`, () => {
        const deepestAcceptedChild = nestedArrays(DEEPEST_ACCEPTED_DEPTH - DEPTH_OF_NOTES_CHILD, TEXT_LEAF);
        const document = documentWithNotes([deepestAcceptedChild, deepestAcceptedChild, []]);

        expect(nestingErrorsOf(document)).toEqual([]);
    });
});

describe('a document nested far beyond the limit', () => {
    it.each(DEPTHS_BEYOND_THE_LIMIT)('rejects a leaf at step %i', (depth) => {
        const document = documentWithLeafAt(ROOT_PLACEMENT, depth, ARRAYS, TEXT_LEAF);

        expect(errorsOf(document)).toEqual([NESTING_ERROR]);
    });

    it.each(CHAIN_SHAPES)(`rejects ${PATHOLOGICAL_DEPTH} steps of $description with the nesting error instead of failing`, (shape) => {
        const document = documentWithNotes(shape.chainOf(PATHOLOGICAL_DEPTH, TEXT_LEAF));

        expect(validator.validate(document)).toStrictEqual({ valid: false, errors: [NESTING_ERROR]});
    });
});

describe('a cycle of plain containers', () => {
    it.each(CYCLES)('is rejected as nested too deep when it is the notes and $description', ({ build }) => {
        const document = { ...ConfigDocument.valid().build(), notes: build() };

        expect(validator.validate(document)).toStrictEqual({ valid: false, errors: [NESTING_ERROR]});
    });

    it.each(CYCLES)('is rejected as nested too deep when it is the whole input and $description', ({ build }) => {
        expect(validator.validate(build())).toStrictEqual({ valid: false, errors: [NESTING_ERROR]});
    });
});
