import { existsSync, readdirSync } from 'fs';
import { join, relative, resolve, sep } from 'path';

export const BYTECODE_DIRECTORY_NAME = '__pycache__';
export const CRAWLIO_MODULE_NAME = 'crawlio';

const ROOT_PROJECT_FILE_NAME = 'pyproject.toml';
const LOCK_FILE_NAME = 'uv.lock';
const CRAWLIO_PACKAGE_PATH = join('src', 'code', 'lambda', 'crawlio');
const CRAWLIO_MODULE_PATH = join('src', CRAWLIO_MODULE_NAME);

export const CRAWLIO_SOURCE_PATH = join(CRAWLIO_PACKAGE_PATH, CRAWLIO_MODULE_PATH);

export class UvWorkspace {
    readonly root: string;

    constructor(workspaceRoot: string) {
        this.root = resolve(workspaceRoot);
    }

    get lockFile(): string {
        return join(this.root, LOCK_FILE_NAME);
    }

    get rootProjectFile(): string {
        return join(this.root, ROOT_PROJECT_FILE_NAME);
    }

    get crawlioPackageDirectory(): string {
        return join(this.root, CRAWLIO_PACKAGE_PATH);
    }

    get crawlioProjectFile(): string {
        return join(this.crawlioPackageDirectory, ROOT_PROJECT_FILE_NAME);
    }

    get crawlioSourceDirectory(): string {
        return join(this.root, CRAWLIO_SOURCE_PATH);
    }

    requireCrawlioProject(): void {
        const missingPaths = [this.rootProjectFile, this.lockFile, this.crawlioProjectFile, this.crawlioSourceDirectory].filter((path) => !existsSync(path));
        if (missingPaths.length > 0) {
            const missingNames = missingPaths.map((path) => relative(this.root, path)).join(', ');

            throw new Error(`${this.root} is not a uv workspace containing crawlio, it is missing: ${missingNames}`);
        }
    }

    crawlioSourceFiles(): string[] {
        return readdirSync(this.crawlioSourceDirectory, { recursive: true, withFileTypes: true })
            .filter((entry) => entry.isFile())
            .map((entry) => relative(this.crawlioSourceDirectory, join(entry.parentPath, entry.name)))
            .filter((path) => !path.split(sep).includes(BYTECODE_DIRECTORY_NAME))
            .sort();
    }
}
