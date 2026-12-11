import { ASCII_WHITESPACE_CHARACTERS, AsciiWhitespace } from './AsciiWhitespace';
import { HiveToken } from './HiveToken';
import { HiveTokenStream } from './HiveTokenStream';
import { HiveTypeError } from './HiveTypeError';
import { quoted } from './ValidationMessage';

const TOKEN_PATTERN = new RegExp(
    `[${ASCII_WHITESPACE_CHARACTERS}]*(?:(?<word>[A-Za-z_][A-Za-z0-9_$]*)|(?<number>[0-9]+)|(?<symbol>[<>(),:])|(?<unexpected>[^]))`,
    'gu'
);

export class HiveTypeTokenizer {
    private readonly asciiWhitespace = new AsciiWhitespace();

    tokenize(text: string): HiveTokenStream {
        const significantText = this.asciiWhitespace.strip(text);
        const tokens = Array.from(significantText.matchAll(TOKEN_PATTERN), (match) => this.tokenOf(match.groups ?? {}));

        return new HiveTokenStream(tokens);
    }

    private tokenOf(groups: Record<string, string | undefined>): HiveToken {
        const { word, number, symbol, unexpected } = groups;
        if (word !== undefined) {
            return { text: word, kind: 'word' };
        }
        if (number !== undefined) {
            return { text: number, kind: 'number' };
        }
        if (symbol !== undefined) {
            return { text: symbol, kind: 'symbol' };
        }

        throw new HiveTypeError(`unexpected character ${quoted(unexpected ?? '')}`);
    }
}
