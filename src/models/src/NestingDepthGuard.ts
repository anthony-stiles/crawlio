import { OwnProperties } from './OwnProperties';
import { messageAt } from './ValidationMessage';

const MAX_NESTING_DEPTH = 64;
const ROOT_POINTER = '';
const TOO_DEEP = `nested deeper than ${MAX_NESTING_DEPTH} levels`;

export class NestingDepthGuard {
    check(input: unknown): readonly string[] {
        return this.isTooDeep(input) ? [messageAt(ROOT_POINTER, TOO_DEEP)] : [];
    }

    private isTooDeep(input: unknown): boolean {
        let containers = this.containersAmong([input]);
        for (let step = 0; step < MAX_NESTING_DEPTH; step += 1) {
            const values = containers.flatMap((container) => this.valuesOf(container));
            if (values.length === 0) {
                return false;
            }
            containers = this.containersAmong(values);
        }

        return true;
    }

    private containersAmong(values: readonly unknown[]): readonly object[] {
        const containers = values.filter((value): value is object => this.isObject(value));

        return [...new Set(containers)];
    }

    private valuesOf(container: object): readonly unknown[] {
        return new OwnProperties(container).values();
    }

    private isObject(value: unknown): boolean {
        return typeof value === 'object' && value !== null;
    }
}
