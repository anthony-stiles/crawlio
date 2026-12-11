import { OwnProperties } from './OwnProperties';
import { messageAt } from './ValidationMessage';

interface JsonLocation {
    readonly value: unknown;
    readonly pointer: string;
}

interface Inspection {
    readonly children: readonly JsonLocation[];
    readonly problem: string | null;
}

const ROOT_POINTER = '';
const NOT_PLAIN_OBJECT = 'must be a plain JSON object';
const NOT_PLAIN_ARRAY = 'must be a plain JSON array';
const OBJECT_CONSTRUCTOR_NAME = 'Object';
const ARRAY_CONSTRUCTOR_NAME = 'Array';
const NOTHING_FOUND: Inspection = { children: [], problem: null };

export class PlainJsonGuard {
    check(input: unknown): readonly string[] {
        const problems: string[] = [];
        const visited = new Set<object>();
        let pending: readonly JsonLocation[] = [{ value: input, pointer: ROOT_POINTER }];
        while (pending.length > 0) {
            const inspections = pending.map((location) => this.inspect(location, visited));
            for (const { problem } of inspections) {
                if (problem !== null) {
                    problems.push(problem);
                }
            }
            pending = inspections.flatMap(({ children }) => children);
        }

        return problems;
    }

    private inspect({ value, pointer }: JsonLocation, visited: Set<object>): Inspection {
        if (!this.isObject(value) || visited.has(value)) {
            return NOTHING_FOUND;
        }
        visited.add(value);
        const properties = new OwnProperties(value);
        const problem = this.problemWith(value, properties);

        return problem === null
            ? { children: this.childrenOf(properties, pointer), problem: null }
            : { children: [], problem: messageAt(pointer, problem) };
    }

    private isObject(value: unknown): value is object {
        return typeof value === 'object' && value !== null;
    }

    private problemWith(value: object, properties: OwnProperties): string | null {
        if (Array.isArray(value)) {
            return this.isPlainArray(value, properties) ? null : NOT_PLAIN_ARRAY;
        }

        return this.isPlainObject(value, properties) ? null : NOT_PLAIN_OBJECT;
    }

    private isPlainObject(value: object, properties: OwnProperties): boolean {
        return this.hasObjectPrototype(value)
            && !properties.hasSymbolKey()
            && !properties.hasAccessor()
            && !properties.hasHiddenEntry();
    }

    private isPlainArray(value: readonly unknown[], properties: OwnProperties): boolean {
        return this.hasArrayPrototype(value)
            && this.hasOnlyIndexKeys(value.length, properties)
            && !properties.hasAccessor()
            && !properties.hasHiddenEntry();
    }

    private hasOnlyIndexKeys(length: number, properties: OwnProperties): boolean {
        const keys = new Set(properties.keys());
        const indexKeysAndLength = length + 1;

        return keys.size === indexKeysAndLength
            && Array.from({ length }, (_, index) => String(index)).every((indexKey) => keys.has(indexKey));
    }

    private hasObjectPrototype(value: object): boolean {
        const prototype: object | null = Object.getPrototypeOf(value);

        return prototype === null || this.isObjectPrototype(prototype);
    }

    private hasArrayPrototype(value: object): boolean {
        const prototype: object | null = Object.getPrototypeOf(value);

        return prototype !== null && this.isArrayPrototype(prototype);
    }

    private isObjectPrototype(prototype: object): boolean {
        return this.isConstructedBy(prototype, OBJECT_CONSTRUCTOR_NAME) && this.endsPrototypeChain(prototype);
    }

    private isArrayPrototype(prototype: object): boolean {
        const parent: object | null = Object.getPrototypeOf(prototype);

        return this.isConstructedBy(prototype, ARRAY_CONSTRUCTOR_NAME) && parent !== null && this.isObjectPrototype(parent);
    }

    private isConstructedBy(prototype: object, constructorName: string): boolean {
        const constructorOfPrototype = new OwnProperties(prototype).dataValue('constructor');

        return typeof constructorOfPrototype === 'function'
            && new OwnProperties(constructorOfPrototype).dataValue('name') === constructorName;
    }

    private endsPrototypeChain(prototype: object): boolean {
        return Object.getPrototypeOf(prototype) === null;
    }

    private childrenOf(properties: OwnProperties, pointer: string): JsonLocation[] {
        return properties.entries().map(([key, child]) => ({ value: child, pointer: `${pointer}/${this.escaped(key)}` }));
    }

    private escaped(segment: string): string {
        return segment.replaceAll('~', '~0').replaceAll('/', '~1');
    }
}
