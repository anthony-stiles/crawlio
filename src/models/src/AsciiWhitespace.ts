export const ASCII_WHITESPACE_CHARACTERS = '\\u0009-\\u000d\\u0020';

const ASCII_WHITESPACE_CHARACTER = new RegExp(`^[${ASCII_WHITESPACE_CHARACTERS}]$`);

export class AsciiWhitespace {
    strip(text: string): string {
        let start = 0;
        let end = text.length;
        while (start < end && this.isWhitespace(text.charAt(start))) {
            start += 1;
        }
        while (end > start && this.isWhitespace(text.charAt(end - 1))) {
            end -= 1;
        }

        return text.slice(start, end);
    }

    private isWhitespace(character: string): boolean {
        return ASCII_WHITESPACE_CHARACTER.test(character);
    }
}
