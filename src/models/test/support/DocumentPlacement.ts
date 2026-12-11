import { ConfigDocument } from './ConfigDocument';

export const ROOT_POINTER = '/';

export function isHolder(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null;
}

export function parsedJson(text: string): unknown {
    return JSON.parse(text);
}

export function valueAt(document: unknown, pointer: string): unknown {
    return pointer === ROOT_POINTER ? document : descend(document, segmentsOf(pointer));
}

export function documentReplacing(document: unknown, pointer: string, replace: (current: unknown) => unknown): unknown {
    if (pointer === ROOT_POINTER) {
        return replace(document);
    }
    const segments = segmentsOf(pointer);
    const key = segments[segments.length - 1];
    const holder = descend(document, segments.slice(0, -1));
    if (!isHolder(holder)) {
        throw new Error(`Pointer ${pointer} has no container in the valid document`);
    }
    holder[key] = replace(holder[key]);

    return document;
}

export function documentHolding(pointer: string, value: unknown): unknown {
    return documentReplacing(ConfigDocument.valid().build(), pointer, () => value);
}

function segmentsOf(pointer: string): string[] {
    return pointer.split('/').slice(1);
}

function descend(root: unknown, segments: readonly string[]): unknown {
    return segments.reduce<unknown>((current, segment) => (isHolder(current) ? current[segment] : undefined), root);
}
