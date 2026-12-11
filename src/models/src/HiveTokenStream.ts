import { DecimalDigits } from './DecimalDigits';
import { HiveToken } from './HiveToken';
import { HiveTypeError } from './HiveTypeError';
import { quoted } from './ValidationMessage';

export class HiveTokenStream {
    private readonly decimalDigits = new DecimalDigits();
    private readonly tokens: readonly HiveToken[];
    private position = 0;

    constructor(tokens: readonly HiveToken[]) {
        this.tokens = tokens;
    }

    next(): HiveToken {
        const token = this.tokens[this.position];
        if (token === undefined) {
            throw new HiveTypeError('unexpected end of type');
        }
        this.position += 1;

        return token;
    }

    nextWord(): string {
        const token = this.next();
        if (token.kind !== 'word') {
            throw new HiveTypeError(`expected a type name but found ${quoted(token.text)}`);
        }

        return token.text;
    }

    nextFieldName(): string {
        const token = this.next();
        if (token.kind === 'symbol') {
            throw new HiveTypeError(`expected a field name but found ${quoted(token.text)}`);
        }

        return token.text;
    }

    expectNumber(): number {
        const token = this.next();
        if (token.kind !== 'number') {
            throw new HiveTypeError(`expected a number but found ${quoted(token.text)}`);
        }

        return this.decimalDigits.valueOf(token.text);
    }

    expectSymbol(symbol: string): void {
        const token = this.next();
        if (token.text !== symbol) {
            throw new HiveTypeError(`expected ${quoted(symbol)} but found ${quoted(token.text)}`);
        }
    }

    acceptSymbol(symbol: string): boolean {
        const accepted = this.tokens[this.position]?.text === symbol;
        if (accepted) {
            this.position += 1;
        }

        return accepted;
    }

    expectExhausted(): void {
        if (this.position < this.tokens.length) {
            throw new HiveTypeError('unexpected input after the type');
        }
    }
}
