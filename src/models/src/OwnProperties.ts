export type OwnEntry = readonly [string, unknown];

const ARRAY_LENGTH_KEY = 'length';

export class OwnProperties {
    private readonly owner: object;

    constructor(owner: object) {
        this.owner = owner;
    }

    keys(): readonly (string | symbol)[] {
        return Reflect.ownKeys(this.owner);
    }

    hasSymbolKey(): boolean {
        return this.keys().some((key) => typeof key === 'symbol');
    }

    hasAccessor(): boolean {
        return this.keys().some((key) => this.isAccessor(key));
    }

    hasHiddenEntry(): boolean {
        return this.entryKeys().some((key) => !this.isEnumerable(key));
    }

    dataValue(key: string): unknown {
        const descriptor = Reflect.getOwnPropertyDescriptor(this.owner, key);

        return descriptor !== undefined && 'value' in descriptor ? descriptor.value : undefined;
    }

    entries(): readonly OwnEntry[] {
        return this.entryKeys()
            .filter((key) => !this.isAccessor(key))
            .map((key): OwnEntry => [key, this.dataValue(key)]);
    }

    values(): readonly unknown[] {
        return this.entries().map(([, value]) => value);
    }

    private entryKeys(): readonly string[] {
        return this.keys().filter((key): key is string => typeof key === 'string' && !this.isArrayLength(key));
    }

    private isEnumerable(key: string): boolean {
        return Reflect.getOwnPropertyDescriptor(this.owner, key)?.enumerable === true;
    }

    private isAccessor(key: string | symbol): boolean {
        const descriptor = Reflect.getOwnPropertyDescriptor(this.owner, key);

        return descriptor !== undefined && !('value' in descriptor);
    }

    private isArrayLength(key: string): boolean {
        return key === ARRAY_LENGTH_KEY && Array.isArray(this.owner);
    }
}
