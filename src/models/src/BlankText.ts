export const PYTHON_WHITESPACE_CHARACTERS = [
    '\\u0009-\\u000d',
    '\\u001c-\\u001f',
    '\\u0020',
    '\\u0085',
    '\\u00a0',
    '\\u1680',
    '\\u2000-\\u200a',
    '\\u2028-\\u2029',
    '\\u202f',
    '\\u205f',
    '\\u3000'
].join('');

const ONLY_WHITESPACE = new RegExp(`^[${PYTHON_WHITESPACE_CHARACTERS}]*$`);

export class BlankText {
    isBlank(text: string): boolean {
        return ONLY_WHITESPACE.test(text);
    }

    strip(text: string): string {
        let start = 0;
        let end = text.length;
        while (start < end && this.isBlank(text.charAt(start))) {
            start += 1;
        }
        while (end > start && this.isBlank(text.charAt(end - 1))) {
            end -= 1;
        }

        return text.slice(start, end);
    }
}
