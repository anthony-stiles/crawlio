import { codePointOf, requireNotLoneSurrogate } from './PatternCharacters';
import { PatternCursor } from './PatternCursor';
import { ClassMember, EscapeReader } from './EscapeReader';
import { PortablePatternViolation } from './PortablePatternViolation';

interface BareOperator {
    readonly character: string;
    readonly position: number;
}

const CLASS_START = '[';
const CLASS_END = ']';
const NEGATION = '^';
const RANGE_OPERATOR = '-';
const DOUBLED_OPERATORS = '&|~';
const BARE_CHARACTER_REJECTIONS: ReadonlyMap<string, string> = new Map([
    [CLASS_START, 'unescaped [ in class'],
    [RANGE_OPERATOR, 'unescaped - in class'],
    [NEGATION, 'unescaped ^ in class']
]);

export class CharacterClassReader {
    private readonly escapes: EscapeReader;
    private lastBareOperator: BareOperator | undefined;

    constructor(private readonly cursor: PatternCursor) {
        this.escapes = new EscapeReader(cursor);
    }

    skipClass(): void {
        const start = this.cursor.position;
        this.lastBareOperator = undefined;
        this.cursor.skip();
        this.cursor.skipIf(NEGATION);
        if (this.cursor.peek() === CLASS_END) {
            throw new PortablePatternViolation('empty character class', start);
        }
        while (this.cursor.peek() !== CLASS_END) {
            this.skipItem();
        }
        this.cursor.skip();
    }

    private skipItem(): void {
        const itemStart = this.cursor.position;
        const low = this.readMember();
        if (this.cursor.peek() !== RANGE_OPERATOR) {
            return;
        }
        if (low.kind === 'shorthand') {
            throw new PortablePatternViolation('class escape as range endpoint', itemStart);
        }
        this.skipRangeEnd(low.codePoint, itemStart);
    }

    private skipRangeEnd(lowCodePoint: number, itemStart: number): void {
        const operatorPosition = this.cursor.position;
        this.cursor.skip();
        if (this.cursor.peek() === CLASS_END) {
            throw new PortablePatternViolation('unescaped - in class', operatorPosition);
        }
        const high = this.readMember();
        if (high.kind === 'shorthand') {
            throw new PortablePatternViolation('class escape as range endpoint', itemStart);
        }
        if (lowCodePoint > high.codePoint) {
            throw new PortablePatternViolation('range out of order', itemStart);
        }
    }

    private readMember(): ClassMember {
        const position = this.cursor.position;
        const character = this.cursor.peek();
        if (character === undefined) {
            throw new PortablePatternViolation('missing ]', position);
        }
        if (character === '\\') {
            return this.escapes.readInsideClass();
        }
        requireNotLoneSurrogate(character, position);
        this.requireNotRejectedBare(character, position);
        this.cursor.skip();
        this.requireNotDoubledOperator(character, position);

        return { kind: 'character', codePoint: codePointOf(character) };
    }

    private requireNotRejectedBare(character: string, position: number): void {
        const reason = BARE_CHARACTER_REJECTIONS.get(character);
        if (reason !== undefined) {
            throw new PortablePatternViolation(reason, position);
        }
    }

    private requireNotDoubledOperator(character: string, position: number): void {
        if (!DOUBLED_OPERATORS.includes(character)) {
            return;
        }
        const previous = this.lastBareOperator;
        if (previous?.character === character && previous.position === position - 1) {
            throw new PortablePatternViolation(`doubled ${character} in class`, position);
        }
        this.lastBareOperator = { character, position };
    }
}
