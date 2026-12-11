import { HiveTokenStream } from './HiveTokenStream';
import { HiveTypeError } from './HiveTypeError';
import { HiveTypeTokenizer } from './HiveTypeTokenizer';
import { quoted } from './ValidationMessage';

const PRIMITIVE_TYPE_NAMES: ReadonlySet<string> = new Set([
    'boolean',
    'tinyint',
    'smallint',
    'int',
    'bigint',
    'float',
    'double',
    'string',
    'binary',
    'date',
    'timestamp',
    'integer',
    'long',
    'short',
    'byte',
    'real'
]);
const MINIMUM_DECIMAL_PRECISION = 1;
const MAXIMUM_DECIMAL_PRECISION = 38;
const MINIMUM_CHARACTER_LENGTH = 1;
const MAXIMUM_TYPE_NESTING = 100;

type TypeBodyParser = (tokens: HiveTokenStream, nesting: number) => void;

export class HiveTypeParser {
    private readonly tokenizer = new HiveTypeTokenizer();
    private readonly bodyParsers: ReadonlyMap<string, TypeBodyParser> = new Map<string, TypeBodyParser>([
        ['decimal', (tokens) => this.parseDecimalBody(tokens)],
        ['char', (tokens) => this.parseCharacterLengthBody(tokens)],
        ['varchar', (tokens) => this.parseCharacterLengthBody(tokens)],
        ['array', (tokens, nesting) => this.parseArrayBody(tokens, this.deepen(nesting))],
        ['map', (tokens, nesting) => this.parseMapBody(tokens, this.deepen(nesting))],
        ['struct', (tokens, nesting) => this.parseStructBody(tokens, this.deepen(nesting))]
    ]);

    violationIn(type: string): string | null {
        try {
            this.parse(type);
        } catch (error) {
            if (error instanceof HiveTypeError) {
                return error.message;
            }
            throw error;
        }

        return null;
    }

    private parse(type: string): void {
        const tokens = this.tokenizer.tokenize(type);
        this.parseType(tokens, 0);
        tokens.expectExhausted();
    }

    private parseType(tokens: HiveTokenStream, nesting: number): void {
        const name = tokens.nextWord();
        const normalizedName = name.toLowerCase();
        if (PRIMITIVE_TYPE_NAMES.has(normalizedName)) {
            return;
        }
        const parseBody = this.bodyParsers.get(normalizedName);
        if (parseBody === undefined) {
            throw new HiveTypeError(`unknown type ${quoted(name)}`);
        }
        parseBody(tokens, nesting);
    }

    private deepen(nesting: number): number {
        if (nesting >= MAXIMUM_TYPE_NESTING) {
            throw new HiveTypeError(`type nesting exceeds ${MAXIMUM_TYPE_NESTING} levels`);
        }

        return nesting + 1;
    }

    private parseDecimalBody(tokens: HiveTokenStream): void {
        if (!tokens.acceptSymbol('(')) {
            return;
        }
        const precision = tokens.expectNumber();
        const scale = tokens.acceptSymbol(',') ? tokens.expectNumber() : 0;
        tokens.expectSymbol(')');
        if (precision < MINIMUM_DECIMAL_PRECISION || precision > MAXIMUM_DECIMAL_PRECISION || scale > precision) {
            throw new HiveTypeError(`invalid decimal precision ${precision} and scale ${scale}`);
        }
    }

    private parseCharacterLengthBody(tokens: HiveTokenStream): void {
        tokens.expectSymbol('(');
        const length = tokens.expectNumber();
        tokens.expectSymbol(')');
        if (length < MINIMUM_CHARACTER_LENGTH) {
            throw new HiveTypeError(`invalid length ${length}`);
        }
    }

    private parseArrayBody(tokens: HiveTokenStream, nesting: number): void {
        tokens.expectSymbol('<');
        this.parseType(tokens, nesting);
        tokens.expectSymbol('>');
    }

    private parseMapBody(tokens: HiveTokenStream, nesting: number): void {
        tokens.expectSymbol('<');
        this.parseType(tokens, nesting);
        tokens.expectSymbol(',');
        this.parseType(tokens, nesting);
        tokens.expectSymbol('>');
    }

    private parseStructBody(tokens: HiveTokenStream, nesting: number): void {
        const lowerCaseFieldNames = new Set<string>();
        tokens.expectSymbol('<');
        do {
            this.parseStructField(tokens, nesting, lowerCaseFieldNames);
        } while (tokens.acceptSymbol(','));
        tokens.expectSymbol('>');
    }

    private parseStructField(tokens: HiveTokenStream, nesting: number, lowerCaseFieldNames: Set<string>): void {
        const fieldName = tokens.nextFieldName();
        const lowerCaseFieldName = fieldName.toLowerCase();
        if (lowerCaseFieldNames.has(lowerCaseFieldName)) {
            throw new HiveTypeError(`duplicate struct field ${quoted(fieldName)} ignoring case`);
        }
        lowerCaseFieldNames.add(lowerCaseFieldName);
        tokens.expectSymbol(':');
        this.parseType(tokens, nesting);
    }
}
