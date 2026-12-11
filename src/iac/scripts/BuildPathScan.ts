import { closeSync, Dirent, openSync, readdirSync, readlinkSync, readSync, realpathSync } from 'fs';
import { join, relative, resolve } from 'path';

export interface BuildPathLeak {
    readonly file: string;
    readonly path: string;
}

const CHUNK_BYTES = 1024 * 1024;
const NOTHING = Buffer.alloc(0);

export class BuildPathScan {
    private readonly chunk = Buffer.allocUnsafe(CHUNK_BYTES);
    private readonly paths: string[];

    constructor(workspaceRoot: string) {
        const root = resolve(workspaceRoot);
        this.paths = [...new Set([root, realpathSync(root)])];
    }

    leaksIn(directory: string): BuildPathLeak[] {
        return readdirSync(directory, { recursive: true, withFileTypes: true }).flatMap((entry) => {
            const file = join(entry.parentPath, entry.name);
            const path = this.paths.find((candidate) => this.holds(entry, file, Buffer.from(candidate)));

            return path === undefined ? [] : [{ file: relative(directory, file), path }];
        });
    }

    private holds(entry: Dirent, file: string, pathBytes: Buffer): boolean {
        if (entry.isSymbolicLink()) {
            return Buffer.from(readlinkSync(file)).includes(pathBytes);
        }

        return entry.isFile() && this.fileHolds(file, pathBytes);
    }

    private fileHolds(file: string, pathBytes: Buffer): boolean {
        const descriptor = openSync(file, 'r');
        try {
            return this.chunksHold(descriptor, pathBytes);
        } finally {
            closeSync(descriptor);
        }
    }

    private chunksHold(descriptor: number, pathBytes: Buffer): boolean {
        let carried = NOTHING;
        let bytesRead: number;
        do {
            bytesRead = readSync(descriptor, this.chunk, 0, CHUNK_BYTES, null);
            const window = Buffer.concat([carried, this.chunk.subarray(0, bytesRead)]);
            if (window.includes(pathBytes)) {
                return true;
            }
            carried = window.subarray(Math.max(0, window.length - pathBytes.length + 1));
        } while (bytesRead > 0);

        return false;
    }
}
