export type JsonValue = string | number | boolean | null | JsonValue[] | JsonObject;

export interface JsonObject {
    [key: string]: JsonValue;
}

export function isJsonObject(value: JsonValue | undefined): value is JsonObject {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function isReference(value: JsonValue | undefined): boolean {
    return isJsonObject(value) && ('Ref' in value || 'Fn::GetAtt' in value);
}

export function asObject(value: JsonValue | undefined): JsonObject {
    if (!isJsonObject(value)) {
        throw new Error(`Expected a JSON object but found ${JSON.stringify(value)}`);
    }

    return value;
}

export function asList(value: JsonValue | undefined): JsonValue[] {
    if (!Array.isArray(value)) {
        throw new Error(`Expected a JSON list but found ${JSON.stringify(value)}`);
    }

    return value;
}

export function asText(value: JsonValue | undefined): string {
    if (typeof value !== 'string') {
        throw new Error(`Expected a JSON string but found ${JSON.stringify(value)}`);
    }

    return value;
}

export function asNumber(value: JsonValue | undefined): number {
    if (typeof value !== 'number') {
        throw new Error(`Expected a JSON number but found ${JSON.stringify(value)}`);
    }

    return value;
}

export function listOf(value: JsonValue | undefined): JsonValue[] {
    if (value === undefined) {
        return [];
    }

    return Array.isArray(value) ? value : [value];
}

export function sortedUnique(values: readonly string[]): string[] {
    return [...new Set(values)].sort();
}

export function logicalIdOf(reference: JsonValue | undefined): string {
    const token = asObject(reference);
    if ('Ref' in token) {
        return asText(token.Ref);
    }
    const attribute = token['Fn::GetAtt'];

    return typeof attribute === 'string' ? attribute.split('.')[0] : asText(asList(attribute)[0]);
}

export function canonicalForm(value: JsonValue): string {
    if (typeof value !== 'object' || value === null) {
        return String(value);
    }
    if (Array.isArray(value)) {
        return `[${value.map(canonicalForm).join(',')}]`;
    }
    if ('Fn::Join' in value) {
        const [delimiter, parts] = asList(value['Fn::Join']);

        return asList(parts).map(canonicalForm).join(asText(delimiter));
    }

    return placeholderFor(value);
}

function placeholderFor(token: JsonObject): string {
    if ('Ref' in token) {
        return `{{Ref:${asText(token.Ref)}}}`;
    }
    if ('Fn::GetAtt' in token) {
        const attribute = token['Fn::GetAtt'];
        const target = typeof attribute === 'string' ? attribute : asList(attribute).map(canonicalForm).join('.');

        return `{{GetAtt:${target}}}`;
    }
    const [kind] = Object.keys(token);

    return `{{${kind}:${JSON.stringify(token[kind]).replace(/["\\]/g, '')}}}`;
}
