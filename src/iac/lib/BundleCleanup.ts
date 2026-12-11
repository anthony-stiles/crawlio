import { readdirSync, rmSync } from 'fs';
import { join } from 'path';
import { BYTECODE_DIRECTORY_NAME } from './UvWorkspace';

export class BundleCleanup {
    constructor(private readonly leftovers: readonly string[]) {}

    run(outputDirectory: string): void {
        for (const leftover of this.leftovers) {
            rmSync(leftover, { recursive: true, force: true });
        }
        this.removeBytecodeCaches(outputDirectory);
    }

    private removeBytecodeCaches(directory: string): void {
        for (const entry of readdirSync(directory, { withFileTypes: true }).filter((candidate) => candidate.isDirectory())) {
            const path = join(directory, entry.name);
            if (entry.name === BYTECODE_DIRECTORY_NAME) {
                rmSync(path, { recursive: true, force: true });
            } else {
                this.removeBytecodeCaches(path);
            }
        }
    }
}
