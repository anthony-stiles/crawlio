export class PatternCursor {
    private readonly codePoints: readonly string[];
    private index = 0;

    constructor(pattern: string) {
        this.codePoints = Array.from(pattern);
    }

    get position(): number {
        return this.index;
    }

    peek(): string | undefined {
        return this.codePoints[this.index];
    }

    take(): string | undefined {
        const codePoint = this.peek();
        this.skip();

        return codePoint;
    }

    skip(): void {
        if (this.index < this.codePoints.length) {
            this.index += 1;
        }
    }

    skipIf(expected: string): boolean {
        if (this.peek() !== expected) {
            return false;
        }
        this.skip();

        return true;
    }

    takeWhile(accepts: (codePoint: string) => boolean, limit = Number.POSITIVE_INFINITY): string {
        let taken = '';
        let codePoint = this.peek();
        while (codePoint !== undefined && taken.length < limit && accepts(codePoint)) {
            taken += codePoint;
            this.skip();
            codePoint = this.peek();
        }

        return taken;
    }
}
