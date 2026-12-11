import { PortablePatternViolation } from './PortablePatternViolation';

const FIRST_SURROGATE = 0xD800;
const LAST_SURROGATE = 0xDFFF;
const HEX_DIGIT = /^[0-9A-Fa-f]$/;
const ASCII_DIGIT = /^[0-9]$/;

export const METACHARACTERS = '\\^$.|?*+()[]{}';

export function codePointOf(character: string): number {
    return character.codePointAt(0) ?? 0;
}

export function isSurrogate(codePoint: number): boolean {
    return codePoint >= FIRST_SURROGATE && codePoint <= LAST_SURROGATE;
}

export function isHexDigit(character: string): boolean {
    return HEX_DIGIT.test(character);
}

export function isAsciiDigit(character: string): boolean {
    return ASCII_DIGIT.test(character);
}

export function requireNotLoneSurrogate(character: string, position: number): void {
    if (isSurrogate(codePointOf(character))) {
        throw new PortablePatternViolation('lone surrogate', position);
    }
}
