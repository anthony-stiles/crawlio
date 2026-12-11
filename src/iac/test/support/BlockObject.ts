import { asObject, JsonObject, JsonValue } from './TemplateJson';

function isText(value: JsonValue): value is string {
    return typeof value === 'string';
}

export class BlockObject {
    static parse(content: string, path: string): BlockObject {
        let parsed: JsonValue;
        try {
            parsed = JSON.parse(content);
        } catch (failure) {
            throw new Error(`${path} is not valid JSON: ${failure instanceof Error ? failure.message : String(failure)}`);
        }

        return new BlockObject(path, parsed);
    }

    private constructor(private readonly path: string, private readonly value: JsonValue) {}

    requireOnlyKeys(expectedKeys: readonly string[]): this {
        const actualKeys = this.memberNames().sort();
        const sortedExpectedKeys = [...expectedKeys].sort();
        if (JSON.stringify(actualKeys) !== JSON.stringify(sortedExpectedKeys)) {
            throw new Error(`${this.path} must have exactly the keys [${sortedExpectedKeys.join(', ')}] but has [${actualKeys.join(', ')}]`);
        }

        return this;
    }

    memberNames(): string[] {
        return Object.keys(this.fields);
    }

    object(key: string): BlockObject {
        return new BlockObject(this.pathOf(key), this.valueOf(key));
    }

    objects(key: string): BlockObject[] {
        const value = this.valueOf(key);
        if (!Array.isArray(value)) {
            throw this.mismatch(key, 'a list of objects', value);
        }

        return value.map((item, index) => new BlockObject(`${this.pathOf(key)}[${index}]`, item));
    }

    text(key: string): string {
        const value = this.valueOf(key);
        if (!isText(value)) {
            throw this.mismatch(key, 'a string', value);
        }

        return value;
    }

    textOrNull(key: string): string | null {
        const value = this.valueOf(key);
        if (value !== null && !isText(value)) {
            throw this.mismatch(key, 'a string or null', value);
        }

        return value;
    }

    flag(key: string): boolean {
        const value = this.valueOf(key);
        if (typeof value !== 'boolean') {
            throw this.mismatch(key, 'true or false', value);
        }

        return value;
    }

    texts(key: string): string[] {
        const value = this.valueOf(key);
        if (!Array.isArray(value) || !value.every(isText)) {
            throw this.mismatch(key, 'a list of strings', value);
        }

        return value;
    }

    sortedUniqueTexts(key: string): string[] {
        const texts = this.texts(key);
        const canonical = [...new Set(texts)].sort();
        if (JSON.stringify(texts) !== JSON.stringify(canonical)) {
            throw new Error(`${this.pathOf(key)} must be sorted and free of duplicates: expected ${JSON.stringify(canonical)} but found ${JSON.stringify(texts)}`);
        }

        return texts;
    }

    private get fields(): JsonObject {
        try {
            return asObject(this.value);
        } catch {
            throw new Error(`${this.path} must be a JSON object but is ${JSON.stringify(this.value)}`);
        }
    }

    private valueOf(key: string): JsonValue {
        if (!Object.hasOwn(this.fields, key)) {
            throw new Error(`${this.path} has no key "${key}"`);
        }

        return this.fields[key];
    }

    private pathOf(key: string): string {
        return `${this.path}.${key}`;
    }

    private mismatch(key: string, expectation: string, value: JsonValue): Error {
        return new Error(`${this.pathOf(key)} must be ${expectation} but is ${JSON.stringify(value)}`);
    }
}
