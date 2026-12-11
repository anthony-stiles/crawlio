const DYNAMIC_REFERENCE_START = '{{resolve:';

export function containsDynamicReference(text: string): boolean {
    return text.includes(DYNAMIC_REFERENCE_START);
}
