import { cpSync, readFileSync } from 'fs';
import { basename, join } from 'path';
import { ScratchDirectory } from './ScratchDirectory';
import {
    CRAWLIO_PACKAGE_DIRECTORY,
    CRAWLIO_PROJECT_FILE,
    CRAWLIO_README_FILE,
    CRAWLIO_SOURCE_DIRECTORY,
    ROOT_PROJECT_FILE,
    ROOT_README_FILE,
    UV_LOCK_FILE
} from './UvWorkspaceFixture';

const WORKSPACE_FILES = [ROOT_PROJECT_FILE, UV_LOCK_FILE, ROOT_README_FILE, CRAWLIO_PROJECT_FILE, CRAWLIO_README_FILE];
const CRAWLIO_PACKAGE_SOURCES = join(CRAWLIO_PACKAGE_DIRECTORY, 'src');
const BYTECODE_DIRECTORY = '__pycache__';

export class UvWorkspaceCopy {
    static of(workspaceRoot: string, name: string): UvWorkspaceCopy {
        const scratch = ScratchDirectory.create(name);
        for (const file of WORKSPACE_FILES) {
            scratch.write(file, readFileSync(join(workspaceRoot, file)));
        }
        cpSync(join(workspaceRoot, CRAWLIO_PACKAGE_SOURCES), scratch.resolve(CRAWLIO_PACKAGE_SOURCES), {
            recursive: true,
            verbatimSymlinks: true,
            filter: (path) => basename(path) !== BYTECODE_DIRECTORY
        });

        return new UvWorkspaceCopy(scratch);
    }

    private constructor(private readonly scratch: ScratchDirectory) {}

    get root(): string {
        return this.scratch.path;
    }

    get lockText(): string {
        return readFileSync(this.scratch.resolve(UV_LOCK_FILE), 'utf8');
    }

    replaceLock(lockText: string): void {
        this.scratch.write(UV_LOCK_FILE, lockText);
    }

    addEmptyCrawlioDirectory(name: string): string {
        return this.scratch.makeDirectory(join(CRAWLIO_SOURCE_DIRECTORY, name));
    }

    addCrawlioSymbolicLink(name: string, target: string): string {
        return this.scratch.linkTo(join(CRAWLIO_SOURCE_DIRECTORY, name), target);
    }

    remove(): void {
        this.scratch.remove();
    }
}
