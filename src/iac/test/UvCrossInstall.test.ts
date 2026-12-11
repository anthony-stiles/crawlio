import { BundlingOptions, DockerImage, ILocalBundling } from 'aws-cdk-lib';
import { existsSync, readFileSync } from 'fs';
import { tmpdir } from 'os';
import { basename, join, relative, resolve, sep } from 'path';
import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';
import { UvCrossInstall } from '../lib/UvCrossInstall';
import {
    dependencyInstallArguments,
    lockedRequirementsExportArguments,
    pinnedUvInstallArguments,
    pinnedUvPath
} from './support/BundlingCommandLines';
import {
    DEPENDENCY_SOURCE_FILES,
    FakeCommandRunner,
    HOST_UV_VERSION_OUTPUT,
    INSTALL_LOCK_FILE,
    RecordedCommand,
    SimulatedFailure
} from './support/FakeCommandRunner';
import { ScratchDirectory } from './support/ScratchDirectory';
import { messageThrownBy } from './support/ThrownMessage';
import { DISTINCT_TOOLCHAIN } from './support/ToolchainVariants';
import {
    CRAWLIO_BYTECODE_FILE,
    CRAWLIO_DATA_FILE,
    CRAWLIO_HIDDEN_FILE,
    CRAWLIO_MODULE_FILE,
    CRAWLIO_NEW_MODULE_FILE,
    CRAWLIO_PACKAGE_DIRECTORY,
    CRAWLIO_SOURCE_DIRECTORY,
    DEEP_NEW_BYTECODE_FILE,
    NESTED_NEW_BYTECODE_FILE,
    UvWorkspaceFixture
} from './support/UvWorkspaceFixture';

const HOST_UV = 'uv';
const BYTECODE_DIRECTORY = '__pycache__';
const UNUSED_BUNDLING_OPTIONS: BundlingOptions = { image: DockerImage.fromRegistry('unused') };
const PROBE_FAILURE_OUTPUT = 'uv: command not found';
const UNUSUAL_WORKSPACE_NAME = 'work space $HOME';
const UNUSUAL_OUTPUT_NAME = 'uv output "quoted" \'single\' $HOME;&';
const DEEP_BYTECODE_DIRECTORY = join('a', 'b', 'c', 'd', 'e', BYTECODE_DIRECTORY);
const DEEP_SOURCE_FILE = join('a', 'b', 'c', 'd', 'e', 'module.py');
const DEEP_NEW_MODULE_FILE = join(CRAWLIO_SOURCE_DIRECTORY, 'adapters', 'aws', 'glue', 'catalog.py');
const CRAWLIO_SOURCE_IN_BUNDLE = 'crawlio';
const EXPECTED_VERSION = CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion;
const VERSION_PIN_TOKEN = /\s+/;
const CONTINUATION = '\\';
const HASH_OPTION = '--hash=sha256:';

const PRECISE_VERSION_REPORTS = [
    `uv ${EXPECTED_VERSION}`,
    `uv ${EXPECTED_VERSION}\n`,
    `uv ${EXPECTED_VERSION} (abc123 2026-07-22)`,
    `uv ${EXPECTED_VERSION} (abc123 2026-07-22)\n`
];

const WRONG_VERSION_REPORTS = [
    'uv 0.11.30',
    'uv 0.11.310',
    'uv 0.11.3',
    'uv 10.11.31',
    'uv 0.11.31rc1',
    'uv-0.11.31',
    'uv 0.11.30 (0.11.31 2026-07-22)',
    ''
];

const FAILING_STEPS = [
    { description: 'installing the pinned uv', position: 1, output: 'error: Hash mismatch for uv', commandStart: 'uv pip install' },
    { description: 'exporting the locked requirements', position: 3, output: 'error: Failed to parse uv.lock', commandStart: 'export' },
    { description: 'installing the dependency wheels', position: 4, output: 'error: No solution found for pyarrow', commandStart: 'pip install' }
];

function commandLineOf({ command, args }: RecordedCommand): string {
    return [command, ...args].join(' ');
}

function copiedCrawlioFiles(...sourceFiles: string[]): string[] {
    return sourceFiles.map((file) => join(CRAWLIO_SOURCE_IN_BUNDLE, relative(CRAWLIO_SOURCE_DIRECTORY, file)));
}

describe('UvCrossInstall', () => {
    let workspace: UvWorkspaceFixture;
    let output: ScratchDirectory;

    function bundleWith(runner: FakeCommandRunner, workspaceRoot: string = workspace.root): boolean {
        const localBundling: ILocalBundling = new UvCrossInstall(workspaceRoot, runner);

        return localBundling.tryBundle(output.path, UNUSED_BUNDLING_OPTIONS);
    }

    function bundleFilesOf(...sourceFiles: string[]): string[] {
        return [...DEPENDENCY_SOURCE_FILES, ...copiedCrawlioFiles(...sourceFiles)].sort();
    }

    function requirementTokensOf(requirements: string | undefined): string[] {
        return String(requirements)
            .split(VERSION_PIN_TOKEN)
            .filter((token) => token !== '' && token !== CONTINUATION);
    }

    beforeEach(() => {
        workspace = UvWorkspaceFixture.create('uv-workspace');
        output = ScratchDirectory.create('uv-output');
    });

    afterEach(() => {
        workspace.remove();
        output.remove();
    });

    describe('given uv is not installed', () => {
        let runner: FakeCommandRunner;
        let bundled: boolean;

        beforeEach(() => {
            runner = FakeCommandRunner.withoutUv(PROBE_FAILURE_OUTPUT);
            bundled = bundleWith(runner);
        });

        it('declines to bundle so that CDK falls back to Docker', () => {
            expect(bundled).toBe(false);
        });

        it('only probes uv with --version', () => {
            expect(runner.commands.map(commandLineOf)).toEqual(['uv --version']);
        });

        it('leaves the output directory empty', () => {
            expect(output.entries()).toEqual([]);
        });
    });

    describe('given uv is installed', () => {
        let runner: FakeCommandRunner;
        let bundled: boolean;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUv();
            bundled = bundleWith(runner);
        });

        it('bundles locally', () => {
            expect(bundled).toBe(true);
        });

        it('probes the host uv with --version before anything else, from the workspace root', () => {
            expect(runner.commands[0]).toEqual({ command: HOST_UV, args: ['--version'], cwd: workspace.root });
        });

        it('installs the pinned uv with the host uv from the hashed requirements, from the workspace root', () => {
            expect(runner.commands[1]).toEqual({ command: HOST_UV, args: pinnedUvInstallArguments(output.path), cwd: workspace.root });
        });

        it('asks the pinned uv for its version', () => {
            expect(runner.commands[2]).toEqual({ command: pinnedUvPath(output.path), args: ['--version'], cwd: workspace.root });
        });

        it('exports the locked runtime requirements of the crawlio package with the pinned uv, keeping the hashes', () => {
            expect(runner.commands[3]).toEqual({
                command: pinnedUvPath(output.path),
                args: lockedRequirementsExportArguments(output.path),
                cwd: workspace.root
            });
        });

        it('installs only hashed prebuilt arm64 wheels for Python 3.14 into the output directory with the pinned uv', () => {
            expect(runner.commands[4]).toEqual({
                command: pinnedUvPath(output.path),
                args: dependencyInstallArguments(output.path),
                cwd: workspace.root
            });
        });

        it('runs the probe, the pinned uv install, its version check and the two pinned uv steps and nothing else', () => {
            expect(runner.commands.map(({ command }) => command)).toEqual([HOST_UV, HOST_UV, ...Array(3).fill(pinnedUvPath(output.path))]);
        });

        it('never asks uv to leave out the hashes', () => {
            expect(runner.commands.flatMap(({ args }) => args)).not.toContain('--no-hashes');
        });

        it('installs from requirements with hashes only, never a path or a package name', () => {
            const installs = runner.commands.filter(({ args }) => args[0] === 'pip');

            expect(installs).toHaveLength(2);
            expect(installs.every(({ args }) => args.includes('--require-hashes') && args.includes('--requirements'))).toBe(true);
        });

        it('does not require the host uv to be the pinned version', () => {
            expect(HOST_UV_VERSION_OUTPUT).not.toContain(EXPECTED_VERSION);
            expect(bundled).toBe(true);
        });

        it('uses no path inside the system temporary directory', () => {
            const usedPaths = runner.commands.flatMap(({ command, args, cwd }) => [command, cwd, ...args]);

            expect(usedPaths.filter((path) => path.startsWith(tmpdir()))).toEqual([]);
        });
    });

    describe('given the pinned uv requirements', () => {
        it('pins uv to the toolchain version with the hash of every pinned wheel and nothing else', () => {
            const runner = FakeCommandRunner.simulatingUv();
            bundleWith(runner);

            const [requirement, ...hashes] = requirementTokensOf(runner.requirementsReadBy(1));

            expect(requirement).toBe(`uv==${EXPECTED_VERSION}`);
            expect([...hashes].sort()).toEqual(CRAWLIO_BUNDLING_TOOLCHAIN.uvWheelSha256.map((hash) => `${HASH_OPTION}${hash}`).sort());
        });

        it('exists when the pinned uv is installed and is gone afterwards', () => {
            const runner = FakeCommandRunner.simulatingUv();
            bundleWith(runner);

            expect(runner.requirementsReadBy(1)).toBeDefined();
            expect(existsSync(join(output.path, 'uv-requirements.txt'))).toBe(false);
        });

        it('hands the dependency install the requirements that uv exported', () => {
            const runner = FakeCommandRunner.simulatingUv();
            bundleWith(runner);

            expect(runner.requirementsReadBy(4)).toBe('boto3==1.40.0\n');
        });
    });

    describe('given a toolchain other than the Crawlio one', () => {
        let runner: FakeCommandRunner;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: `uv ${DISTINCT_TOOLCHAIN.uvVersion}` });
            const localBundling: ILocalBundling = new UvCrossInstall(workspace.root, runner, DISTINCT_TOOLCHAIN);
            localBundling.tryBundle(output.path, UNUSED_BUNDLING_OPTIONS);
        });

        it('pins the uv version and wheel hashes of that toolchain', () => {
            const [requirement, ...hashes] = requirementTokensOf(runner.requirementsReadBy(1));

            expect(requirement).toBe(`uv==${DISTINCT_TOOLCHAIN.uvVersion}`);
            expect(hashes).toEqual(DISTINCT_TOOLCHAIN.uvWheelSha256.map((hash) => `${HASH_OPTION}${hash}`));
        });

        it('installs for the Python version and platform of that toolchain', () => {
            expect(runner.commands[4].args).toEqual(
                dependencyInstallArguments(output.path, { pythonPlatform: DISTINCT_TOOLCHAIN.pythonPlatform, pythonVersion: DISTINCT_TOOLCHAIN.pythonVersion })
            );
        });
    });

    describe.each(PRECISE_VERSION_REPORTS)('given the pinned uv reports %j', (versionReport) => {
        it('goes on to export and install', () => {
            const runner = FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: versionReport });

            expect(bundleWith(runner)).toBe(true);
            expect(runner.commands).toHaveLength(5);
        });
    });

    describe.each(WRONG_VERSION_REPORTS)('given the pinned uv reports %j', (versionReport) => {
        let runner: FakeCommandRunner;
        let message: string;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: versionReport });
            message = messageThrownBy(() => bundleWith(runner));
        });

        it('fails naming the expected version and the reported output', () => {
            expect(message).toContain(EXPECTED_VERSION);
            expect(message).toContain(versionReport);
        });

        it('runs no later command', () => {
            expect(runner.commands).toHaveLength(3);
        });
    });

    describe('given the pinned uv cannot report its version', () => {
        let runner: FakeCommandRunner;
        let message: string;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUv({ position: 2, output: 'Bad CPU type in executable' });
            message = messageThrownBy(() => bundleWith(runner));
        });

        it('fails instead of declining to bundle, naming the command line and its output', () => {
            expect(message).toContain(commandLineOf(runner.commands[2]));
            expect(message).toContain('Bad CPU type in executable');
        });

        it('runs no later command', () => {
            expect(runner.commands).toHaveLength(3);
        });
    });

    describe('given the crawlio sources contain data files, hidden files and bytecode', () => {
        const sourceFiles = [CRAWLIO_NEW_MODULE_FILE, CRAWLIO_DATA_FILE, CRAWLIO_HIDDEN_FILE, DEEP_NEW_MODULE_FILE];
        let crawlioArguments: string[];

        beforeEach(() => {
            sourceFiles.forEach((file, index) => workspace.write(file, `source ${index}\n`));
            workspace.write(NESTED_NEW_BYTECODE_FILE, 'bytecode');
            workspace.write(DEEP_NEW_BYTECODE_FILE, 'bytecode');
            const runner = FakeCommandRunner.simulatingUv();
            bundleWith(runner);
            crawlioArguments = runner.commands.flatMap(({ args }) => args).filter((arg) => arg.includes(CRAWLIO_PACKAGE_DIRECTORY));
        });

        it('copies every source file into the crawlio directory of the bundle, keeping the layout', () => {
            expect(output.files()).toEqual(bundleFilesOf(CRAWLIO_MODULE_FILE, ...sourceFiles));
        });

        it('copies the content of each file', () => {
            const copied = copiedCrawlioFiles(...sourceFiles).map((file) => readFileSync(output.resolve(file), 'utf8'));

            expect(copied).toEqual(sourceFiles.map((_file, index) => `source ${index}\n`));
        });

        it('installs no crawlio distribution, so that no metadata records where it was built', () => {
            expect(output.files().filter((file) => file.includes('.dist-info') && file.startsWith('crawlio'))).toEqual([]);
            expect(output.files().filter((file) => basename(file) === 'direct_url.json')).toEqual([]);
        });

        it('never installs the crawlio package directory', () => {
            expect(crawlioArguments).toEqual([]);
        });

        it('leaves the workspace sources and their bytecode in place', () => {
            expect(existsSync(join(workspace.root, CRAWLIO_BYTECODE_FILE))).toBe(true);
            expect(existsSync(join(workspace.root, DEEP_NEW_BYTECODE_FILE))).toBe(true);
        });
    });

    describe('given a workspace without the crawlio sources', () => {
        it('fails and names the missing source directory', () => {
            workspace.delete(CRAWLIO_SOURCE_DIRECTORY);

            expect(messageThrownBy(() => bundleWith(FakeCommandRunner.simulatingUv()))).toContain(CRAWLIO_SOURCE_DIRECTORY);
        });
    });

    describe('given uv installs everything and leaves its own files behind', () => {
        beforeEach(() => {
            output.write(join('stale', 'old.py'), 'stale');
            bundleWith(FakeCommandRunner.simulatingUv());
        });

        it('removes the pinned uv requirements, the pinned uv, the exported requirements, the install lock and the console scripts', () => {
            const leftovers = output.entries().filter((entry) => ['uv-requirements.txt', '.uv', 'requirements.txt', INSTALL_LOCK_FILE, 'bin'].includes(entry.split(sep)[0]));

            expect(leftovers).toEqual([]);
        });

        it('removes every __pycache__ directory at any depth', () => {
            const bytecodeDirectories = output.entries().filter((entry) => basename(entry) === BYTECODE_DIRECTORY);

            expect(bytecodeDirectories).toEqual([]);
        });

        it('keeps every installed dependency file and the copied crawlio sources', () => {
            expect(output.files()).toEqual([...bundleFilesOf(CRAWLIO_MODULE_FILE), join('stale', 'old.py')].sort());
        });
    });

    describe.each(FAILING_STEPS)('given $description fails', ({ description, position, output: failureOutput, commandStart }) => {
        let runner: FakeCommandRunner;
        let message: string;

        beforeEach(() => {
            const failure: SimulatedFailure = { position, output: failureOutput };
            runner = FakeCommandRunner.simulatingUv(failure);
            message = messageThrownBy(() => bundleWith(runner));
        });

        it('names the failing step in the error', () => {
            expect(message).toMatch(new RegExp(`^${description}`, 'i'));
        });

        it('names the failing command line in the error', () => {
            expect(message).toContain(commandStart);
            expect(message).toContain(commandLineOf(runner.commands[position]));
        });

        it('includes the output of the failing command in the error', () => {
            expect(message).toContain(failureOutput);
        });

        it('runs no later command', () => {
            expect(runner.commands).toHaveLength(position + 1);
        });
    });

    describe('given a workspace path with spaces and shell characters', () => {
        let unusualWorkspace: UvWorkspaceFixture;
        let runner: FakeCommandRunner;

        beforeEach(() => {
            unusualWorkspace = UvWorkspaceFixture.create(UNUSUAL_WORKSPACE_NAME);
            runner = FakeCommandRunner.simulatingUv();
            bundleWith(runner, unusualWorkspace.root);
        });

        afterEach(() => {
            unusualWorkspace.remove();
        });

        it('runs every command from the workspace root exactly as it is', () => {
            expect(runner.commands.map(({ cwd }) => cwd)).toEqual(Array(5).fill(unusualWorkspace.root));
        });

        it('copies the crawlio sources of that workspace', () => {
            expect(output.files()).toEqual(bundleFilesOf(CRAWLIO_MODULE_FILE));
        });
    });

    describe('given a workspace path relative to the working directory', () => {
        let runner: FakeCommandRunner;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUv();
            bundleWith(runner, relative(process.cwd(), workspace.root));
        });

        it('runs every command from a directory that resolves to the real workspace root', () => {
            expect(runner.commands.map(({ cwd }) => resolve(cwd))).toEqual(Array(5).fill(workspace.root));
        });

        it('copies the crawlio sources of that workspace', () => {
            expect(output.files()).toEqual(bundleFilesOf(CRAWLIO_MODULE_FILE));
        });
    });

    describe('given an output directory with spaces and shell characters', () => {
        let unusualOutput: ScratchDirectory;
        let runner: FakeCommandRunner;

        beforeEach(() => {
            unusualOutput = ScratchDirectory.create(UNUSUAL_OUTPUT_NAME);
            runner = FakeCommandRunner.simulatingUv();
            const localBundling: ILocalBundling = new UvCrossInstall(workspace.root, runner);
            localBundling.tryBundle(unusualOutput.path, UNUSED_BUNDLING_OPTIONS);
        });

        afterEach(() => {
            unusualOutput.remove();
        });

        it('passes the output paths to uv exactly as they are', () => {
            expect(runner.commands.slice(1).map(({ command, args }) => ({ command, args }))).toEqual([
                { command: HOST_UV, args: pinnedUvInstallArguments(unusualOutput.path) },
                { command: pinnedUvPath(unusualOutput.path), args: ['--version']},
                { command: pinnedUvPath(unusualOutput.path), args: lockedRequirementsExportArguments(unusualOutput.path) },
                { command: pinnedUvPath(unusualOutput.path), args: dependencyInstallArguments(unusualOutput.path) }
            ]);
        });

        it('still removes everything but the installed dependencies and the crawlio sources', () => {
            expect(unusualOutput.files()).toEqual(bundleFilesOf(CRAWLIO_MODULE_FILE));
        });
    });

    describe('given an output directory that still holds files from an earlier run', () => {
        beforeEach(() => {
            output.write('requirements.txt', 'stale==0.0.1\n');
            output.write('uv-requirements.txt', 'uv==0.0.1\n');
            output.write(join('.uv', 'bin', 'uv'), 'stale');
            output.write(join('stale', BYTECODE_DIRECTORY, 'old.pyc'));
            bundleWith(FakeCommandRunner.simulatingUv());
        });

        it('removes the stale requirements, the stale pinned uv and the stale bytecode', () => {
            expect(output.files()).toEqual(bundleFilesOf(CRAWLIO_MODULE_FILE));
        });
    });

    describe('given bytecode caches deep in the installed tree', () => {
        beforeEach(() => {
            output.write(join(DEEP_BYTECODE_DIRECTORY, 'module.cpython-314.pyc'));
            output.write(join(DEEP_BYTECODE_DIRECTORY, 'nested', 'extra.pyc'));
            output.write(DEEP_SOURCE_FILE);
            bundleWith(FakeCommandRunner.simulatingUv());
        });

        it('removes the cache directories including everything inside them', () => {
            expect(output.entries().filter((entry) => entry.split(sep).includes(BYTECODE_DIRECTORY))).toEqual([]);
        });

        it('keeps the source files next to them', () => {
            expect(output.files()).toContain(DEEP_SOURCE_FILE);
        });
    });
});
