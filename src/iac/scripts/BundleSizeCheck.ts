import { Dirent, lstatSync, readdirSync } from 'fs';
import { join } from 'path';

export interface BundleVerdict {
    readonly withinLimit: boolean;
    readonly bytes: number;
    readonly limitBytes: number;
}

export class BundleSizeCheck {
    static readonly LIMIT_BYTES = 230 * 1024 * 1024;

    constructor(private readonly limitBytes: number = BundleSizeCheck.LIMIT_BYTES) {}

    measure(directory: string): number {
        return readdirSync(directory, { withFileTypes: true }).reduce((totalBytes, entry) => totalBytes + this.sizeOf(directory, entry), 0);
    }

    verdict(directory: string): BundleVerdict {
        const bytes = this.measure(directory);

        return { withinLimit: bytes <= this.limitBytes, bytes, limitBytes: this.limitBytes };
    }

    private sizeOf(directory: string, entry: Dirent): number {
        const path = join(directory, entry.name);
        if (entry.isDirectory()) {
            return this.measure(path);
        }

        return entry.isFile() ? lstatSync(path).size : 0;
    }
}
