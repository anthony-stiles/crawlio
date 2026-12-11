import { ConfigValidator } from '../src';
import { ConfigDocument, JsonObject } from './support/ConfigDocument';
import { ROOT_POINTER, documentReplacing, isHolder } from './support/DocumentPlacement';
import { parquetTable } from './support/TableDocuments';
import { configOf } from './support/ValidationExpectations';

interface Placement {
    readonly description: string;
    readonly disguise: (document: unknown, traps: TrappedMethods) => unknown;
}

interface Scenario {
    readonly description: string;
    readonly build: () => JsonObject;
}

interface WrongShape {
    readonly description: string;
    readonly pointer: string;
    readonly build: () => unknown;
}

const TRAPPED_NAMES: readonly (string | symbol)[] = [
    'flatMap',
    'map',
    'filter',
    'forEach',
    'some',
    'every',
    'reduce',
    'includes',
    'indexOf',
    'find',
    'slice',
    'join',
    'concat',
    'keys',
    'values',
    'entries',
    'hasOwnProperty',
    'toJSON',
    'valueOf',
    'toString',
    Symbol.iterator,
    Symbol.toPrimitive
];

const validator = new ConfigValidator();

class TrappedMethods {
    private readonly calls: string[] = [];
    private readonly objectPrototype = this.trapped(Object.create(null), Object);
    private readonly arrayPrototype = this.trapped(Object.create(this.objectPrototype), Array);

    callsMade(): readonly string[] {
        return [...this.calls];
    }

    disguised(value: unknown): unknown {
        if (Array.isArray(value)) {
            return Object.setPrototypeOf([...value], this.arrayPrototype);
        }
        if (isHolder(value)) {
            return Object.setPrototypeOf({ ...value }, this.objectPrototype);
        }

        return value;
    }

    disguisedEverywhere(value: unknown): unknown {
        if (Array.isArray(value)) {
            return this.disguised(value.map((item) => this.disguisedEverywhere(item)));
        }
        if (isHolder(value)) {
            return this.disguised(Object.fromEntries(Object.entries(value).map(([key, child]) => [key, this.disguisedEverywhere(child)])));
        }

        return value;
    }

    private trapped(prototype: object, constructorFunction: ObjectConstructor | ArrayConstructor): object {
        Object.defineProperty(prototype, 'constructor', { value: constructorFunction, writable: true, configurable: true });
        for (const name of TRAPPED_NAMES) {
            Object.defineProperty(prototype, name, { value: () => this.trip(name), writable: true, configurable: true });
        }

        return prototype;
    }

    private trip(name: string | symbol): never {
        const label = String(name);
        this.calls.push(label);
        throw new Error(`${label} was called on an object of the caller`);
    }
}

function at(description: string, pointer: string): Placement {
    return {
        description,
        disguise: (document, traps) => documentReplacing(document, pointer, (value) => traps.disguised(value))
    };
}

function baseDocument(): ConfigDocument {
    return ConfigDocument.valid().set('/defaults/compatibility', { readers: ['athena-v3', 'spark-4']});
}

function hasOnlyStandardPrototypes(value: unknown): boolean {
    if (Array.isArray(value)) {
        return Object.getPrototypeOf(value) === Array.prototype && value.every(hasOnlyStandardPrototypes);
    }
    if (isHolder(value)) {
        return Object.getPrototypeOf(value) === Object.prototype && Object.values(value).every(hasOnlyStandardPrototypes);
    }

    return true;
}

function expectSameResultAsPlainInput(traps: TrappedMethods, disguisedInput: unknown, plainInput: unknown): void {
    const validateDisguisedInput = (): unknown => validator.validate(disguisedInput);

    expect(validateDisguisedInput).not.toThrow();
    expect(traps.callsMade()).toEqual([]);
    expect(validateDisguisedInput()).toStrictEqual(validator.validate(plainInput));
}

const PLACEMENTS: Placement[] = [
    at('the root', ROOT_POINTER),
    at('the table list', '/tables'),
    at('a table', '/tables/1'),
    at('the defaults', '/defaults'),
    at('the default partition keys', '/defaults/partitionKeys'),
    at('the default readers', '/defaults/compatibility/readers'),
    at('a column list', '/tables/1/columns'),
    at('a table format', '/tables/1/format'),
    at('an exclude list', '/tables/2/exclude'),
    at('the events of a sink filter', '/sinks/1/filter/events'),
    { description: 'every array and object', disguise: (document, traps) => traps.disguisedEverywhere(document) }
];

const SCENARIOS: Scenario[] = [
    { description: 'a valid document', build: () => baseDocument().build() },
    {
        description: 'schema errors beside a bad bucket',
        build: () => baseDocument()
            .set('/version', 2)
            .set('/defaults/mode', 'paused')
            .set('/tables/0/format/type', 'orc')
            .set('/tables/1/location', 's3://BAD/')
            .build()
    },
    {
        description: 'semantic errors',
        build: () => baseDocument()
            .set('/tables/0/location', 's3://BAD/')
            .set('/tables/1/location', 's3://BAD/x/')
            .set('/tables/3', parquetTable('customers', 's3://example-lake/lake/customers/archive/'))
            .set('/defaults/partitionKeys/1/name', 'arrivalyear')
            .set('/defaults/compatibility/readers', ['unknown', 'hive-3'])
            .set('/sinks/1/busName', ' ')
            .build()
    }
];

const WRONG_SHAPES: WrongShape[] = [
    { description: 'an array as the whole input', pointer: ROOT_POINTER, build: () => [parquetTable('inventory', 's3://example-lake/lake/inventory/')]},
    { description: 'an object as the table list', pointer: '/tables', build: () => ({ 0: parquetTable('inventory', 's3://example-lake/lake/inventory/') }) },
    { description: 'an array as a table', pointer: '/tables/0', build: () => ['inventory', 's3://example-lake/lake/inventory/']}
];

describe.each(PLACEMENTS)('a lookalike prototype on $description', ({ disguise }) => {
    it.each(SCENARIOS)('is validated by its content in $description without calling anything of the caller', ({ build }) => {
        const traps = new TrappedMethods();

        expectSameResultAsPlainInput(traps, disguise(build(), traps), build());
    });

    it('leaves a valid document with a config of fresh plain containers equal to the plain input', () => {
        const traps = new TrappedMethods();

        const config = configOf(disguise(baseDocument().build(), traps));

        expect(config).toStrictEqual(baseDocument().build());
        expect(hasOnlyStandardPrototypes(config)).toBe(true);
    });
});

describe.each(WRONG_SHAPES)('a lookalike prototype on $description', ({ pointer, build }) => {
    it('is validated by its content without calling anything of the caller', () => {
        const traps = new TrappedMethods();
        const disguisedInput = documentReplacing(baseDocument().build(), pointer, () => traps.disguised(build()));
        const plainInput = documentReplacing(baseDocument().build(), pointer, build);

        expectSameResultAsPlainInput(traps, disguisedInput, plainInput);
    });
});
