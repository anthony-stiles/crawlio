import { ConfigValidator, CrawlioConfig } from '../../src';

const validator = new ConfigValidator();

export const ERROR_FORMAT = /^\/\S*: .+/;

export function configOf(input: unknown): CrawlioConfig {
    const result = validator.validate(input);
    if (!result.valid) {
        throw new Error(`Expected the document to be valid but it was rejected: ${result.errors.join('; ')}`);
    }

    return result.config;
}

export function errorsOf(input: unknown): readonly string[] {
    const result = validator.validate(input);
    if (result.valid) {
        throw new Error('Expected the document to be invalid but it was accepted');
    }

    return result.errors;
}

export function expectAccepted(input: unknown): void {
    const expectedConfig = structuredClone(input);

    expect(validator.validate(input)).toStrictEqual({ valid: true, config: expectedConfig });
}

export function expectErrorAt(input: unknown, pointer: string, ...messageFragments: string[]): void {
    expect(errorsOf(input)).toEqual(expect.arrayContaining([errorAt(pointer, ...messageFragments)]));
}

export function expectErrorWithin(input: unknown, pointer: string): void {
    expect(errorsOf(input)).toEqual(expect.arrayContaining([errorWithin(pointer)]));
}

export function errorAt(pointer: string, ...messageFragments: string[]): unknown {
    const fragmentLookaheads = messageFragments.map((fragment) => `(?=.*${escapeRegExp(fragment)})`).join('');

    return expect.stringMatching(new RegExp(`^${escapeRegExp(pointer)}: ${fragmentLookaheads}`));
}

export function errorWithin(pointer: string): unknown {
    return expect.stringMatching(new RegExp(`^${escapeRegExp(pointer)}(/[^:]*)?: `));
}

function escapeRegExp(text: string): string {
    return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}
