const ESCAPE_SEQUENCE = /\\./gs;
const SHORTHAND_ESCAPE_LETTERS = 'dDwWsSbB';

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function patternsIn(node: unknown): string[] {
    if (Array.isArray(node)) {
        return node.flatMap((item) => patternsIn(item));
    }
    if (!isRecord(node)) {
        return [];
    }

    return Object.entries(node).flatMap(([key, child]) => [
        ...(key === 'pattern' && typeof child === 'string' ? [child] : []),
        ...(key === 'patternProperties' && isRecord(child) ? Object.keys(child) : []),
        ...patternsIn(child)
    ]);
}

export function shorthandEscapesIn(patternSource: string): string[] {
    const escapes = patternSource.match(ESCAPE_SEQUENCE) ?? [];

    return escapes.filter((escape) => SHORTHAND_ESCAPE_LETTERS.includes(escape[1]));
}
