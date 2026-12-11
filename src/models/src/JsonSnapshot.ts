import { OwnProperties } from './OwnProperties';

interface PendingCopy {
    readonly source: object;
    readonly copy: object;
}

export class JsonSnapshot {
    private readonly input: unknown;
    private readonly copies = new Map<object, object>();
    private readonly unfilled: PendingCopy[] = [];

    constructor(input: unknown) {
        this.input = input;
    }

    value(): unknown {
        const root = this.copyOf(this.input);
        let pending = this.unfilled.pop();
        while (pending !== undefined) {
            this.fill(pending);
            pending = this.unfilled.pop();
        }

        return root;
    }

    private copyOf(value: unknown): unknown {
        if (typeof value !== 'object' || value === null) {
            return value;
        }
        const existing = this.copies.get(value);
        if (existing !== undefined) {
            return existing;
        }
        const copy = Array.isArray(value) ? [] : {};
        this.copies.set(value, copy);
        this.unfilled.push({ source: value, copy });

        return copy;
    }

    private fill({ source, copy }: PendingCopy): void {
        for (const [key, child] of new OwnProperties(source).entries()) {
            Object.defineProperty(copy, key, {
                value: this.copyOf(child),
                enumerable: true,
                writable: true,
                configurable: true
            });
        }
    }
}
