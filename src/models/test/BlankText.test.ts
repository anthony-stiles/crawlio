import { BlankText } from '../src/BlankText';

interface CodePointRange {
    readonly first: number;
    readonly last: number;
}

interface NamedCharacter {
    readonly name: string;
    readonly character: string;
}

const MAX_CODE_POINT = 0x10ffff;

const PYTHON_WHITESPACE_RANGES: CodePointRange[] = [
    { first: 0x09, last: 0x0d },
    { first: 0x1c, last: 0x20 },
    { first: 0x85, last: 0x85 },
    { first: 0xa0, last: 0xa0 },
    { first: 0x1680, last: 0x1680 },
    { first: 0x2000, last: 0x200a },
    { first: 0x2028, last: 0x2029 },
    { first: 0x202f, last: 0x202f },
    { first: 0x205f, last: 0x205f },
    { first: 0x3000, last: 0x3000 }
];

const INVISIBLE_NON_WHITESPACE: NamedCharacter[] = [
    { name: 'a byte order mark', character: '\ufeff' },
    { name: 'a zero width space', character: '\u200b' },
    { name: 'a zero width non-joiner', character: '\u200c' },
    { name: 'a zero width joiner', character: '\u200d' },
    { name: 'a word joiner', character: '\u2060' },
    { name: 'a Mongolian vowel separator', character: '\u180e' },
    { name: 'a null character', character: '\u0000' },
    { name: 'a soft hyphen', character: '\u00ad' },
    { name: 'a Hangul filler', character: '\u3164' },
    { name: 'a braille blank', character: '\u2800' },
    { name: 'a left-to-right mark', character: '\u200e' },
    { name: 'a variation selector', character: '\ufe0f' },
    { name: 'an astral tag character', character: '\u{e0020}' },
    { name: 'a lone high surrogate', character: '\ud800' },
    { name: 'a lone low surrogate', character: '\udc00' }
];

const PYTHON_WHITESPACE_CODE_POINTS: number[] = PYTHON_WHITESPACE_RANGES.flatMap(({ first, last }) => (
    Array.from({ length: last - first + 1 }, (_value, offset) => first + offset)
));

const WHITESPACE_CHARACTERS: string[] = PYTHON_WHITESPACE_CODE_POINTS.map((codePoint) => String.fromCodePoint(codePoint));

const ALL_WHITESPACE = WHITESPACE_CHARACTERS.join('');

const blankText = new BlankText();

describe('blank text', () => {
    it('is blank for exactly the code points that Python strips', () => {
        const blankCodePoints = Array.from({ length: MAX_CODE_POINT + 1 }, (_value, codePoint) => codePoint)
            .filter((codePoint) => blankText.isBlank(String.fromCodePoint(codePoint)));

        expect(blankCodePoints).toStrictEqual(PYTHON_WHITESPACE_CODE_POINTS);
    });

    it('is blank for the empty string', () => {
        expect(blankText.isBlank('')).toBe(true);
    });

    it('is blank for every whitespace character together', () => {
        expect(blankText.isBlank(ALL_WHITESPACE)).toBe(true);
    });

    it('is blank for every whitespace character in reverse order', () => {
        expect(blankText.isBlank([...WHITESPACE_CHARACTERS].reverse().join(''))).toBe(true);
    });

    it.each(WHITESPACE_CHARACTERS)('is blank for a run of %j', (character) => {
        expect(blankText.isBlank(character.repeat(50))).toBe(true);
    });

    it.each(INVISIBLE_NON_WHITESPACE)('is not blank for $name', ({ character }) => {
        expect(blankText.isBlank(character)).toBe(false);
    });

    it.each(INVISIBLE_NON_WHITESPACE)('is not blank for whitespace around $name', ({ character }) => {
        expect(blankText.isBlank(`${ALL_WHITESPACE}${character}${ALL_WHITESPACE}`)).toBe(false);
    });

    it.each([
        { placement: 'before the whitespace', text: `x${ALL_WHITESPACE}` },
        { placement: 'between the whitespace', text: `${ALL_WHITESPACE}x${ALL_WHITESPACE}` },
        { placement: 'after the whitespace', text: `${ALL_WHITESPACE}x` },
        { placement: 'between single spaces', text: ' x ' }
    ])('is not blank with a letter $placement', ({ text }) => {
        expect(blankText.isBlank(text)).toBe(false);
    });

    it.each(['0', '_', '-', '.', '\u{1F600}', 'ä', '\u3042'])('is not blank for the visible character %j between spaces', (character) => {
        expect(blankText.isBlank(` ${character}\t`)).toBe(false);
    });
});
