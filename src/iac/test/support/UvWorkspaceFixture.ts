import { readFileSync } from 'fs';
import { join } from 'path';
import { ScratchDirectory } from './ScratchDirectory';

export const UV_LOCK_FILE = 'uv.lock';
export const ROOT_PROJECT_FILE = 'pyproject.toml';
export const ROOT_README_FILE = 'README.md';
export const CRAWLIO_PACKAGE_DIRECTORY = join('src', 'code', 'lambda', 'crawlio');
export const CRAWLIO_PROJECT_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'pyproject.toml');
export const CRAWLIO_README_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'README.md');
export const CRAWLIO_SOURCE_DIRECTORY = join(CRAWLIO_PACKAGE_DIRECTORY, 'src', 'crawlio');
export const CRAWLIO_MODULE_FILE = join(CRAWLIO_SOURCE_DIRECTORY, '__init__.py');
export const CRAWLIO_RENAMED_MODULE_FILE = join(CRAWLIO_SOURCE_DIRECTORY, 'renamed.py');
export const CRAWLIO_DATA_FILE = join(CRAWLIO_SOURCE_DIRECTORY, 'py.typed');
export const CRAWLIO_HIDDEN_FILE = join(CRAWLIO_SOURCE_DIRECTORY, '.hidden');
export const CRAWLIO_TEST_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'test', 'test_handlers.py');
export const CRAWLIO_LOOKALIKE_BYTECODE_FILE = join(CRAWLIO_SOURCE_DIRECTORY, '__pycache__copy', 'data.txt');
export const DEEP_NEW_BYTECODE_FILE = join(CRAWLIO_SOURCE_DIRECTORY, 'adapters', 'aws', 'glue', '__pycache__', 'g.pyc');
export const CRAWLIO_NEW_MODULE_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'src', 'crawlio', 'handlers', 'ingest.py');
export const CRAWLIO_BYTECODE_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'src', 'crawlio', '__pycache__', 'm.pyc');
export const CRAWLIO_NEW_BYTECODE_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'src', 'crawlio', '__pycache__', 'n.pyc');
export const NESTED_NEW_BYTECODE_FILE = join(CRAWLIO_PACKAGE_DIRECTORY, 'src', 'crawlio', 'handlers', '__pycache__', 'z.pyc');
export const NODE_MODULES_FILE = join('node_modules', 'x', 'index.js');
export const NODE_MODULES_NEW_FILE = join('node_modules', 'y', 'index.js');
export const INFRASTRUCTURE_FILE = join('src', 'iac', 'lib', 'Other.ts');
export const INFRASTRUCTURE_NEW_FILE = join('src', 'iac', 'lib', 'Another.ts');
export const VIRTUAL_ENVIRONMENT_FILE = join('.venv', 'lib', 'x.py');
export const VIRTUAL_ENVIRONMENT_NEW_FILE = join('.venv', 'lib', 'y.py');

const ROOT_PROJECT_CONTENT = [
    '[project]',
    'name = "workspace"',
    'version = "0.1.0"',
    'requires-python = ">=3.14"',
    'dependencies = ["crawlio"]',
    '',
    '[tool.uv.workspace]',
    'members = ["src/code/lambda/crawlio"]',
    '',
    '[tool.uv.sources]',
    'crawlio = { workspace = true }',
    ''
].join('\n');

const CRAWLIO_PROJECT_CONTENT = [
    '[project]',
    'name = "crawlio"',
    'version = "0.1.0"',
    'readme = "README.md"',
    'requires-python = ">=3.14"',
    'dependencies = ["pydantic>=2.12"]',
    ''
].join('\n');

const UV_LOCK_CONTENT = ['version = 1', 'requires-python = ">=3.14"', ''].join('\n');

export class UvWorkspaceFixture {
    static create(name: string): UvWorkspaceFixture {
        const scratch = ScratchDirectory.create(name);
        scratch.write(ROOT_PROJECT_FILE, ROOT_PROJECT_CONTENT);
        scratch.write(UV_LOCK_FILE, UV_LOCK_CONTENT);
        scratch.write(CRAWLIO_PROJECT_FILE, CRAWLIO_PROJECT_CONTENT);
        scratch.write(CRAWLIO_README_FILE, '# crawlio\n');
        scratch.write(CRAWLIO_MODULE_FILE, 'VERSION = "0.1.0"\n');
        scratch.write(CRAWLIO_BYTECODE_FILE, 'bytecode');
        scratch.write(NODE_MODULES_FILE, 'module.exports = {};\n');
        scratch.write(INFRASTRUCTURE_FILE, 'export const OTHER = 1;\n');
        scratch.write(VIRTUAL_ENVIRONMENT_FILE, 'VALUE = 1\n');

        return new UvWorkspaceFixture(scratch);
    }

    private constructor(private readonly scratch: ScratchDirectory) {}

    get root(): string {
        return this.scratch.path;
    }

    write(relativePath: string, content: string): void {
        this.scratch.write(relativePath, content);
    }

    read(relativePath: string): string {
        return readFileSync(this.scratch.resolve(relativePath), 'utf8');
    }

    delete(relativePath: string): void {
        this.scratch.delete(relativePath);
    }

    rename(relativePath: string, newRelativePath: string): void {
        this.scratch.rename(relativePath, newRelativePath);
    }

    touch(relativePath: string, modifiedAt: Date): void {
        this.scratch.touch(relativePath, modifiedAt);
    }

    remove(): void {
        this.scratch.remove();
    }
}
