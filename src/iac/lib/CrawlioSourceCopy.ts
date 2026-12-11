import { cpSync, existsSync } from 'fs';
import { basename, join } from 'path';
import { BYTECODE_DIRECTORY_NAME, CRAWLIO_MODULE_NAME, UvWorkspace } from './UvWorkspace';

export class CrawlioSourceCopy {
    constructor(private readonly workspace: UvWorkspace) {}

    into(outputDirectory: string): void {
        const sourceDirectory = this.workspace.crawlioSourceDirectory;
        if (!existsSync(sourceDirectory)) {
            throw new Error(`The crawlio sources are missing: ${sourceDirectory}`);
        }
        cpSync(sourceDirectory, join(outputDirectory, CRAWLIO_MODULE_NAME), {
            recursive: true,
            verbatimSymlinks: true,
            filter: (path) => basename(path) !== BYTECODE_DIRECTORY_NAME
        });
    }
}
