import { METACHARACTERS, codePointOf, isHexDigit, isSurrogate } from './PatternCharacters';
import { PatternCursor } from './PatternCursor';
import { PortablePatternViolation } from './PortablePatternViolation';

export type ClassMember =
    | { readonly kind: 'shorthand' }
    | { readonly kind: 'character'; readonly codePoint: number };

export type EscapeMeaning = ClassMember | { readonly kind: 'boundary' };

const SHORTHAND_LETTERS = 'dDwWsS';
const BOUNDARY_LETTERS = 'bB';
const ESCAPABLE_IN_CLASS = `${METACHARACTERS}-`;
const CONTROL_CODE_POINTS: ReadonlyMap<string, number> = new Map([
    ['t', 0x09],
    ['n', 0x0A],
    ['r', 0x0D]
]);
const HEX_RADIX = 16;
const HEX_ESCAPE_WIDTH = 2;
const UNICODE_ESCAPE_WIDTH = 4;

export class EscapeReader {
    constructor(private readonly cursor: PatternCursor) {}

    readOutsideClass(): EscapeMeaning {
        const start = this.cursor.position;
        const letter = this.takeLetterAfterBackslash(start);
        if (BOUNDARY_LETTERS.includes(letter)) {
            return { kind: 'boundary' };
        }

        return this.memberOf(letter, start, METACHARACTERS);
    }

    readInsideClass(): ClassMember {
        const start = this.cursor.position;
        const letter = this.takeLetterAfterBackslash(start);

        return this.memberOf(letter, start, ESCAPABLE_IN_CLASS);
    }

    private takeLetterAfterBackslash(start: number): string {
        this.cursor.skip();
        const letter = this.cursor.take();
        if (letter === undefined) {
            throw new PortablePatternViolation('incomplete escape \\', start);
        }

        return letter;
    }

    private memberOf(letter: string, start: number, escapableCharacters: string): ClassMember {
        if (SHORTHAND_LETTERS.includes(letter)) {
            return { kind: 'shorthand' };
        }
        const controlCodePoint = CONTROL_CODE_POINTS.get(letter);
        if (controlCodePoint !== undefined) {
            return { kind: 'character', codePoint: controlCodePoint };
        }
        if (letter === 'x') {
            return { kind: 'character', codePoint: this.hexadecimalValue(HEX_ESCAPE_WIDTH, 'x', start) };
        }
        if (letter === 'u') {
            return { kind: 'character', codePoint: this.unicodeValue(start) };
        }
        if (escapableCharacters.includes(letter)) {
            return { kind: 'character', codePoint: codePointOf(letter) };
        }

        throw new PortablePatternViolation(`unsupported escape \\${letter}`, start);
    }

    private unicodeValue(start: number): number {
        const value = this.hexadecimalValue(UNICODE_ESCAPE_WIDTH, 'u', start);
        if (isSurrogate(value)) {
            throw new PortablePatternViolation('surrogate \\u escape', start);
        }

        return value;
    }

    private hexadecimalValue(width: number, letter: string, start: number): number {
        const digits = this.cursor.takeWhile(isHexDigit, width);
        if (digits.length < width) {
            throw new PortablePatternViolation(`malformed \\${letter} escape`, start);
        }

        return Number.parseInt(digits, HEX_RADIX);
    }
}
