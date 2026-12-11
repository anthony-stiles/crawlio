import { spawnSync } from 'child_process';
import { existsSync } from 'fs';
import { UvCrossInstall } from '../lib/UvCrossInstall';
import { pinnedUvPath } from './support/BundlingCommandLines';
import { ScratchDirectory } from './support/ScratchDirectory';
import { neverStartedProcess, spawnedProcess, spawnSyncFailingAt, spawnSyncSucceedingAsUv } from './support/SpawnedProcesses';
import { messageThrownBy } from './support/ThrownMessage';
import { UvWorkspaceFixture } from './support/UvWorkspaceFixture';

jest.mock('child_process');

const spawnSyncMock = jest.mocked(spawnSync);

interface SpawnedCall {
    readonly command: string;
    readonly args: readonly string[];
    readonly options: Record<string, unknown>;
}

const DEFAULT_MAX_BUFFER_BYTES = 1024 * 1024;
const SPAWN_FAILURE_MESSAGE = 'spawnSync uv ENOENT';
const FAILED_STEP_OUTPUT = 'error: No solution found for pyarrow\n';
const FAILED_STEP_EXIT_CODE = 17;
const FIRST_STEP_COMMAND_LINE = 'uv pip install --require-hashes --only-binary :all: --no-deps --target';
const EXPORT_COMMAND_LINE = 'export --package crawlio --no-dev --frozen --no-emit-workspace --output-file';
const UNUSUAL_WORKSPACE_NAME = 'work space "quoted" \'single\' $(touch pwned) ;&';
const PROBE_CALL = 0;
const PINNED_UV_INSTALL_CALL = 1;
const PINNED_UV_VERSION_CALL = 2;
const EXPORT_CALL = 3;
const DEPENDENCY_INSTALL_CALL = 4;
const COMMANDS_IN_A_BUNDLE = 5;

describe('UvCrossInstall with the default command runner', () => {
    let workspace: UvWorkspaceFixture;
    let output: ScratchDirectory;

    function bundle(workspaceRoot: string = workspace.root): boolean {
        return new UvCrossInstall(workspaceRoot).tryBundle(output.path);
    }

    function spawnedCall(index: number): SpawnedCall {
        const [command, args = [], options] = spawnSyncMock.mock.calls[index];
        const spawnOptions: Record<string, unknown> = { ...options };

        return { command, args, options: spawnOptions };
    }

    beforeEach(() => {
        spawnSyncMock.mockReset();
        workspace = UvWorkspaceFixture.create('uv-spawn-workspace');
        output = ScratchDirectory.create('uv-spawn-output');
    });

    afterEach(() => {
        workspace.remove();
        output.remove();
    });

    describe('given uv cannot be started at all', () => {
        beforeEach(() => {
            spawnSyncMock.mockReturnValue(neverStartedProcess(new Error(SPAWN_FAILURE_MESSAGE)));
        });

        it('declines to bundle so that CDK falls back to Docker instead of failing', () => {
            expect(bundle()).toBe(false);
        });

        it('stops after the probe', () => {
            bundle();

            expect(spawnSyncMock).toHaveBeenCalledTimes(1);
        });
    });

    describe('given uv disappears after the probe', () => {
        it('fails with the spawn error and the command line', () => {
            spawnSyncMock.mockReturnValueOnce(spawnedProcess({})).mockReturnValueOnce(neverStartedProcess(new Error(SPAWN_FAILURE_MESSAGE)));

            const message = messageThrownBy(() => bundle());

            expect(message).toContain(SPAWN_FAILURE_MESSAGE);
            expect(message).toContain(FIRST_STEP_COMMAND_LINE);
        });
    });

    describe('given a uv step exits with a non-zero status', () => {
        let message: string;

        beforeEach(() => {
            spawnSyncMock
                .mockReturnValueOnce(spawnedProcess({}))
                .mockReturnValueOnce(spawnedProcess({ status: FAILED_STEP_EXIT_CODE, stdout: 'Resolved 3 packages\n', stderr: FAILED_STEP_OUTPUT }));
            message = messageThrownBy(() => bundle());
        });

        it('fails with the command line', () => {
            expect(message).toContain(FIRST_STEP_COMMAND_LINE);
        });

        it('includes what uv wrote to standard error', () => {
            expect(message).toContain(FAILED_STEP_OUTPUT);
        });

        it('includes what uv wrote to standard output', () => {
            expect(message).toContain('Resolved 3 packages');
        });

        it('includes the exit status', () => {
            expect(message).toMatch(new RegExp(`\\b${FAILED_STEP_EXIT_CODE}\\b`));
        });

        it('runs no later step', () => {
            expect(spawnSyncMock).toHaveBeenCalledTimes(2);
        });
    });

    describe('given a uv step is killed by a signal', () => {
        it('names the signal in the error', () => {
            spawnSyncMock.mockReturnValueOnce(spawnedProcess({})).mockReturnValueOnce(spawnedProcess({ status: null, signal: 'SIGKILL' }));

            expect(messageThrownBy(() => bundle())).toContain('SIGKILL');
        });
    });

    describe('given every uv command succeeds', () => {
        beforeEach(() => {
            spawnSyncMock.mockImplementation(spawnSyncSucceedingAsUv());
        });

        it('bundles locally', () => {
            expect(bundle()).toBe(true);
        });

        it('runs the probe and the pinned uv install as the bare uv command, then the pinned uv by its absolute path', () => {
            bundle();

            expect(spawnSyncMock.mock.calls.map(([command]) => command)).toEqual(['uv', 'uv', ...Array(3).fill(pinnedUvPath(output.path))]);
        });

        it('runs the steps in the order probe, pinned uv install, version check, export, dependency install', () => {
            bundle();

            expect(spawnedCall(PROBE_CALL).args).toEqual(['--version']);
            expect(spawnedCall(PINNED_UV_INSTALL_CALL).args.slice(0, 3)).toEqual(['pip', 'install', '--require-hashes']);
            expect(spawnedCall(PINNED_UV_VERSION_CALL).args).toEqual(['--version']);
            expect(spawnedCall(EXPORT_CALL).args[0]).toBe('export');
            expect(spawnedCall(DEPENDENCY_INSTALL_CALL).args.slice(0, 3)).toEqual(['pip', 'install', '--require-hashes']);
        });

        it('runs every command in the workspace root', () => {
            bundle();

            expect(spawnSyncMock.mock.calls.map(([, , options]) => options?.cwd)).toEqual(Array(COMMANDS_IN_A_BUNDLE).fill(workspace.root));
        });

        it('reads the output as text', () => {
            bundle();

            expect(spawnedCall(PROBE_CALL).options).toMatchObject({ encoding: 'utf8' });
        });

        it('allows more output than the default buffer so that verbose uv output cannot abort a step', () => {
            bundle();

            expect(spawnedCall(DEPENDENCY_INSTALL_CALL).options.maxBuffer).toBeGreaterThan(DEFAULT_MAX_BUFFER_BYTES);
        });

        it('does not run the commands through a shell', () => {
            bundle();

            expect(spawnSyncMock.mock.calls.some(([, , options]) => options?.shell)).toBe(false);
        });

        it('copies the crawlio sources into the output directory', () => {
            bundle();

            expect(existsSync(output.resolve('crawlio', '__init__.py'))).toBe(true);
        });
    });

    describe('given the pinned uv reports another version than the pinned one', () => {
        let message: string;

        beforeEach(() => {
            spawnSyncMock.mockImplementation(spawnSyncSucceedingAsUv('0.11.30'));
            message = messageThrownBy(() => bundle());
        });

        it('fails naming the reported output', () => {
            expect(message).toContain('uv 0.11.30');
        });

        it('runs no later step', () => {
            expect(spawnSyncMock).toHaveBeenCalledTimes(PINNED_UV_VERSION_CALL + 1);
        });
    });

    describe('given the export step fails', () => {
        it('names the pinned uv export command line and runs no dependency install', () => {
            spawnSyncMock.mockImplementation(spawnSyncFailingAt(EXPORT_CALL, spawnedProcess({ status: FAILED_STEP_EXIT_CODE, stderr: FAILED_STEP_OUTPUT })));

            const message = messageThrownBy(() => bundle());

            expect(message).toContain(`${pinnedUvPath(output.path)} ${EXPORT_COMMAND_LINE}`);
            expect(spawnSyncMock).toHaveBeenCalledTimes(EXPORT_CALL + 1);
        });
    });

    describe('given a workspace path with spaces, quotes and shell syntax', () => {
        let unusualWorkspace: UvWorkspaceFixture;

        beforeEach(() => {
            spawnSyncMock.mockImplementation(spawnSyncSucceedingAsUv());
            unusualWorkspace = UvWorkspaceFixture.create(UNUSUAL_WORKSPACE_NAME);
            bundle(unusualWorkspace.root);
        });

        afterEach(() => {
            unusualWorkspace.remove();
        });

        it('runs every command in that workspace root, which is handed to the process as one untouched working directory', () => {
            expect(spawnSyncMock.mock.calls.map(([, , options]) => options?.cwd)).toEqual(Array(COMMANDS_IN_A_BUNDLE).fill(unusualWorkspace.root));
        });

        it('copies the crawlio sources from that workspace', () => {
            expect(existsSync(output.resolve('crawlio', '__init__.py'))).toBe(true);
        });
    });
});
