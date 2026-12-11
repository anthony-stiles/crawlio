import { BundleFingerprint } from '../lib/BundleFingerprint';
import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';
import { UvWorkspace } from '../lib/UvWorkspace';
import { FINGERPRINTED_TOOLCHAIN_VARIANTS, SWAPPED_PYTHON_FIELDS_VARIANT } from './support/ToolchainVariants';
import {
    CRAWLIO_BYTECODE_FILE,
    CRAWLIO_DATA_FILE,
    CRAWLIO_HIDDEN_FILE,
    CRAWLIO_LOOKALIKE_BYTECODE_FILE,
    CRAWLIO_MODULE_FILE,
    CRAWLIO_NEW_BYTECODE_FILE,
    CRAWLIO_NEW_MODULE_FILE,
    CRAWLIO_PROJECT_FILE,
    CRAWLIO_README_FILE,
    CRAWLIO_RENAMED_MODULE_FILE,
    CRAWLIO_TEST_FILE,
    DEEP_NEW_BYTECODE_FILE,
    INFRASTRUCTURE_FILE,
    INFRASTRUCTURE_NEW_FILE,
    NESTED_NEW_BYTECODE_FILE,
    NODE_MODULES_FILE,
    NODE_MODULES_NEW_FILE,
    ROOT_PROJECT_FILE,
    ROOT_README_FILE,
    UV_LOCK_FILE,
    UvWorkspaceFixture,
    VIRTUAL_ENVIRONMENT_FILE,
    VIRTUAL_ENVIRONMENT_NEW_FILE
} from './support/UvWorkspaceFixture';

interface WorkspaceChange {
    readonly description: string;
    readonly path: string;
}

const RECIPE_TEXT = 'install the locked wheels';
const CHANGED_CONTENT = 'changed content\n';
const SAME_LENGTH_CONTENT = 'VERSION = "0.1.1"\n';
const SHA256_HEX = /^[0-9a-f]{64}$/;
const EARLIER_MODIFICATION_TIME = new Date('2001-02-03T04:05:06Z');

const CHANGES_THAT_CHANGE_THE_DIGEST: readonly WorkspaceChange[] = [
    { description: 'the lock file changes', path: UV_LOCK_FILE },
    { description: 'the root pyproject.toml changes', path: ROOT_PROJECT_FILE },
    { description: 'the crawlio pyproject.toml changes', path: CRAWLIO_PROJECT_FILE },
    { description: 'a crawlio source file changes', path: CRAWLIO_MODULE_FILE },
    { description: 'a crawlio source file is added', path: CRAWLIO_NEW_MODULE_FILE },
    { description: 'a non-Python data file in the crawlio sources is added', path: CRAWLIO_DATA_FILE },
    { description: 'a hidden file in the crawlio sources is added', path: CRAWLIO_HIDDEN_FILE },
    { description: 'a file in a directory merely named like a bytecode cache is added', path: CRAWLIO_LOOKALIKE_BYTECODE_FILE }
];

const CHANGES_THAT_KEEP_THE_DIGEST: readonly WorkspaceChange[] = [
    { description: 'a file in node_modules changes', path: NODE_MODULES_FILE },
    { description: 'a file is added to node_modules', path: NODE_MODULES_NEW_FILE },
    { description: 'a file under src/iac changes', path: INFRASTRUCTURE_FILE },
    { description: 'a file is added under src/iac', path: INFRASTRUCTURE_NEW_FILE },
    { description: 'a file in .venv changes', path: VIRTUAL_ENVIRONMENT_FILE },
    { description: 'a file is added to .venv', path: VIRTUAL_ENVIRONMENT_NEW_FILE },
    { description: 'a bytecode cache file changes', path: CRAWLIO_BYTECODE_FILE },
    { description: 'a bytecode cache file is added', path: CRAWLIO_NEW_BYTECODE_FILE },
    { description: 'a bytecode cache directory is added', path: NESTED_NEW_BYTECODE_FILE },
    { description: 'a bytecode cache directory is added four levels deep', path: DEEP_NEW_BYTECODE_FILE },
    { description: 'the README in the workspace root changes', path: ROOT_README_FILE },
    { description: 'the crawlio README changes', path: CRAWLIO_README_FILE },
    { description: 'a crawlio test file is added', path: CRAWLIO_TEST_FILE }
];

function digestOf(workspaceRoot: string, toolchain: BundlingToolchain = CRAWLIO_BUNDLING_TOOLCHAIN, recipeText: string = RECIPE_TEXT): string {
    return new BundleFingerprint(new UvWorkspace(workspaceRoot), toolchain, recipeText).digest();
}

describe('BundleFingerprint', () => {
    let workspace: UvWorkspaceFixture;

    beforeEach(() => {
        workspace = UvWorkspaceFixture.create('fingerprint');
    });

    afterEach(() => {
        workspace.remove();
    });

    it('is a sha256 hex digest', () => {
        expect(digestOf(workspace.root)).toMatch(SHA256_HEX);
    });

    it('is the same for the same inputs', () => {
        expect(digestOf(workspace.root)).toBe(digestOf(workspace.root));
    });

    it('is the same however often it is asked for', () => {
        const fingerprint = new BundleFingerprint(new UvWorkspace(workspace.root), CRAWLIO_BUNDLING_TOOLCHAIN, RECIPE_TEXT);

        expect(fingerprint.digest()).toBe(fingerprint.digest());
    });

    describe('given an identical workspace somewhere else', () => {
        let twin: UvWorkspaceFixture;

        beforeEach(() => {
            twin = UvWorkspaceFixture.create('fingerprint-twin');
        });

        afterEach(() => {
            twin.remove();
        });

        it('is the same, so that a cached asset is reused on another machine', () => {
            expect(digestOf(twin.root)).toBe(digestOf(workspace.root));
        });
    });

    describe.each(CHANGES_THAT_CHANGE_THE_DIGEST)('when $description', ({ path }) => {
        it('changes the digest', () => {
            const digestBefore = digestOf(workspace.root);

            workspace.write(path, CHANGED_CONTENT);

            expect(digestOf(workspace.root)).not.toBe(digestBefore);
        });
    });

    describe.each(CHANGES_THAT_KEEP_THE_DIGEST)('when $description', ({ path }) => {
        it('keeps the digest', () => {
            const digestBefore = digestOf(workspace.root);

            workspace.write(path, CHANGED_CONTENT);

            expect(digestOf(workspace.root)).toBe(digestBefore);
        });
    });

    describe('given more changes to the crawlio sources', () => {
        it('changes when a source file changes without changing its size', () => {
            const digestBefore = digestOf(workspace.root);

            workspace.write(CRAWLIO_MODULE_FILE, SAME_LENGTH_CONTENT);

            expect(digestOf(workspace.root)).not.toBe(digestBefore);
        });

        it('changes when a source file is renamed', () => {
            const digestBefore = digestOf(workspace.root);

            workspace.rename(CRAWLIO_MODULE_FILE, CRAWLIO_RENAMED_MODULE_FILE);

            expect(digestOf(workspace.root)).not.toBe(digestBefore);
        });

        it('changes when a source file is deleted', () => {
            workspace.write(CRAWLIO_NEW_MODULE_FILE, CHANGED_CONTENT);
            const digestBefore = digestOf(workspace.root);

            workspace.delete(CRAWLIO_NEW_MODULE_FILE);

            expect(digestOf(workspace.root)).not.toBe(digestBefore);
        });

        it('ignores modification times', () => {
            const digestBefore = digestOf(workspace.root);

            workspace.touch(CRAWLIO_MODULE_FILE, EARLIER_MODIFICATION_TIME);
            workspace.touch(UV_LOCK_FILE, EARLIER_MODIFICATION_TIME);

            expect(digestOf(workspace.root)).toBe(digestBefore);
        });
    });

    describe('given the root and crawlio pyproject.toml swap contents', () => {
        it('changes the digest', () => {
            workspace.write(ROOT_PROJECT_FILE, 'root\n');
            workspace.write(CRAWLIO_PROJECT_FILE, 'crawlio\n');
            const digestBefore = digestOf(workspace.root);

            workspace.write(ROOT_PROJECT_FILE, 'crawlio\n');
            workspace.write(CRAWLIO_PROJECT_FILE, 'root\n');

            expect(digestOf(workspace.root)).not.toBe(digestBefore);
        });
    });

    describe('given another recipe text', () => {
        it('changes the digest', () => {
            expect(digestOf(workspace.root, CRAWLIO_BUNDLING_TOOLCHAIN, `${RECIPE_TEXT} differently`)).not.toBe(digestOf(workspace.root));
        });
    });

    describe.each(FINGERPRINTED_TOOLCHAIN_VARIANTS)('given another $description in the toolchain', ({ toolchain }) => {
        it('changes the digest', () => {
            expect(digestOf(workspace.root, toolchain)).not.toBe(digestOf(workspace.root));
        });
    });

    describe('given the Python version and platform swapped in the toolchain', () => {
        it('changes the digest', () => {
            expect(digestOf(workspace.root, SWAPPED_PYTHON_FIELDS_VARIANT.toolchain)).not.toBe(digestOf(workspace.root));
        });
    });
});
