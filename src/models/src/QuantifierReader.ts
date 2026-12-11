import { isAsciiDigit } from './PatternCharacters';
import { PatternCursor } from './PatternCursor';
import { MAX_REPETITION_COUNT } from './PortablePatternLimits';
import { PortablePatternViolation } from './PortablePatternViolation';

interface RepetitionBounds {
    readonly lower: string;
    readonly upper: string | undefined;
}

const MAX_COUNT_DIGITS = String(MAX_REPETITION_COUNT).length;

export class QuantifierReader {
    constructor(private readonly cursor: PatternCursor) {}

    skipQuantifier(): void {
        if (this.cursor.peek() === '{') {
            this.skipBraces();
        } else {
            this.cursor.skip();
        }
    }

    private skipBraces(): void {
        const start = this.cursor.position;
        this.cursor.skip();
        const bounds = this.readBounds();
        if (bounds === undefined) {
            throw new PortablePatternViolation('unescaped {', start);
        }
        this.requireWithinLimits(bounds, start);
    }

    private readBounds(): RepetitionBounds | undefined {
        const lower = this.readCount();
        if (lower === '') {
            return undefined;
        }
        if (this.cursor.skipIf('}')) {
            return { lower, upper: lower };
        }
        if (!this.cursor.skipIf(',')) {
            return undefined;
        }
        const upper = this.readCount();

        return this.cursor.skipIf('}') ? { lower, upper: upper === '' ? undefined : upper } : undefined;
    }

    private readCount(): string {
        return this.cursor.takeWhile(isAsciiDigit);
    }

    private requireWithinLimits({ lower, upper }: RepetitionBounds, start: number): void {
        [lower, upper].forEach((count) => this.requireCountWithinLimit(count, start));
        if (upper !== undefined && Number(lower) > Number(upper)) {
            throw new PortablePatternViolation('repetition range out of order', start);
        }
    }

    private requireCountWithinLimit(count: string | undefined, start: number): void {
        if (count === undefined) {
            return;
        }
        if (count.length > MAX_COUNT_DIGITS) {
            throw new PortablePatternViolation(`repetition count with more than ${MAX_COUNT_DIGITS} digits`, start);
        }
        if (Number(count) > MAX_REPETITION_COUNT) {
            throw new PortablePatternViolation(`repetition count above ${MAX_REPETITION_COUNT}`, start);
        }
    }
}
