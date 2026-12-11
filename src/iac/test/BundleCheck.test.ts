import { spawnSync } from 'child_process';
import { relative } from 'path';
import { BundleCheck } from '../scripts/BundleCheck';
import { BundleSizeCheck, BundleVerdict } from '../scripts/BundleSizeCheck';
import { pinnedUvPath } from './support/BundlingCommandLines';
import { FakeCommandRunner, InstalledFiles, SimulatedFailure } from './support/FakeCommandRunner';
import { ScratchDirectory } from './support/ScratchDirectory';
import { spawnSyncDelegatingTo } from './support/SpawnedProcesses';
import { UvWorkspaceFixture } from './support/UvWorkspaceFixture';

jest.mock('child_process');

const spawnSyncMock = jest.mocked(spawnSync);

const DEFAULT_LIMIT_REPORT = 'Limit: 241172480 bytes (230.0 MiB)';
const FAILING_STEP_OUTPUT = 'error: No solution found for pyarrow';
const MEASUREMENT_FAILURE_MESSAGE = 'EACCES: permission denied, scandir bundle';
const INSTALL_WHEELS_STEP: SimulatedFailure = { position: 4, output: FAILING_STEP_OUTPUT };
const DIRECT_URL_FILE = 'crawlio-0.1.0.dist-info/direct_url.json';
const KNOWN_REPORT_LINES = /^(Unzipped bundle|Limit:|The bundle is within the limit)/;
const MEBIBYTE = 1024 * 1024;
const CHUNK_BOUNDARIES = [64 * 1024, MEBIBYTE, 2 * MEBIBYTE];

class UnmeasurableBundle extends BundleSizeCheck {
    verdict(): BundleVerdict {
        throw new Error(MEASUREMENT_FAILURE_MESSAGE);
    }
}

describe('BundleCheck', () => {
    let workspace: UvWorkspaceFixture;
    let scratch: ScratchDirectory;
    let bundleDirectory: string;
    let standardOutput: jest.SpiedFunction<typeof process.stdout.write>;
    let standardError: jest.SpiedFunction<typeof process.stderr.write>;

    function writtenTo(stream: jest.SpiedFunction<typeof process.stdout.write>): string {
        return stream.mock.calls.map(([chunk]) => String(chunk)).join('');
    }

    function runWith(runner: FakeCommandRunner, sizeCheck?: BundleSizeCheck, directory: string = bundleDirectory): number {
        spawnSyncMock.mockImplementation(spawnSyncDelegatingTo(runner));

        return new BundleCheck(workspace.root, directory, sizeCheck).run();
    }

    function bundledBytes(): number {
        return new BundleSizeCheck().measure(bundleDirectory);
    }

    beforeEach(() => {
        spawnSyncMock.mockReset();
        workspace = UvWorkspaceFixture.create('bundle-check-workspace');
        scratch = ScratchDirectory.create('bundle-check');
        bundleDirectory = scratch.resolve('asset');
        standardOutput = jest.spyOn(process.stdout, 'write').mockImplementation(() => true);
        standardError = jest.spyOn(process.stderr, 'write').mockImplementation(() => true);
    });

    afterEach(() => {
        standardOutput.mockRestore();
        standardError.mockRestore();
        workspace.remove();
        scratch.remove();
    });

    describe('given uv and a bundle within the default limit', () => {
        let runner: FakeCommandRunner;
        let exitCode: number;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUv();
            exitCode = runWith(runner);
        });

        it('exits with status 0', () => {
            expect(exitCode).toBe(0);
        });

        it('bundles once with the probe, the pinned uv install and the three pinned uv steps, never Docker', () => {
            expect(runner.commands.map(({ command }) => command)).toEqual(['uv', 'uv', ...Array(3).fill(pinnedUvPath(bundleDirectory))]);
        });

        it('reports the exact byte count and the MiB of the bundle directory', () => {
            const bytes = bundledBytes();

            expect(writtenTo(standardOutput)).toContain(`Unzipped bundle: ${bytes} bytes (${(bytes / (1024 * 1024)).toFixed(1)} MiB) in ${bundleDirectory}`);
        });

        it('reports the 230 MiB limit in bytes and MiB', () => {
            expect(writtenTo(standardOutput)).toContain(DEFAULT_LIMIT_REPORT);
        });

        it('says that the bundle is within the limit', () => {
            expect(writtenTo(standardOutput)).toContain('The bundle is within the limit');
        });

        it('writes nothing to standard error', () => {
            expect(writtenTo(standardError)).toBe('');
        });
    });

    describe('given a bundle of exactly the limit', () => {
        it('exits with status 0', () => {
            runWith(FakeCommandRunner.simulatingUv());
            const bytes = bundledBytes();

            const exitCode = runWith(FakeCommandRunner.simulatingUv(), new BundleSizeCheck(bytes));

            expect(exitCode).toBe(0);
        });
    });

    describe('given a bundle one byte over the limit', () => {
        let exitCode: number;
        let bytes: number;

        beforeEach(() => {
            runWith(FakeCommandRunner.simulatingUv());
            bytes = bundledBytes();
            standardOutput.mockClear();
            exitCode = runWith(FakeCommandRunner.simulatingUv(), new BundleSizeCheck(bytes - 1));
        });

        it('exits with status 1', () => {
            expect(exitCode).toBe(1);
        });

        it('says that the bundle is over the limit', () => {
            expect(writtenTo(standardError)).toContain('over the limit');
        });

        it('still reports the size and the limit it was measured against', () => {
            expect(writtenTo(standardOutput)).toContain(`Unzipped bundle: ${bytes} bytes`);
            expect(writtenTo(standardOutput)).toContain(`Limit: ${bytes - 1} bytes`);
        });

        it('does not claim that the bundle is within the limit', () => {
            expect(writtenTo(standardOutput)).not.toContain('within the limit');
        });
    });

    describe('given uv is not installed', () => {
        let runner: FakeCommandRunner;
        let exitCode: number;

        beforeEach(() => {
            scratch.write('asset/stale/old.py', 'stale');
            runner = FakeCommandRunner.withoutUv('uv: command not found');
            exitCode = runWith(runner);
        });

        it('exits with status 1', () => {
            expect(exitCode).toBe(1);
        });

        it('tells the user to install uv and that Docker is never used', () => {
            expect(writtenTo(standardError)).toMatch(/uv is not installed.*never falls back to Docker/);
        });

        it('only probes uv', () => {
            expect(runner.commands).toHaveLength(1);
        });

        it('reports no size', () => {
            expect(writtenTo(standardOutput)).toBe('');
        });

        it('leaves an empty bundle directory rather than the stale one', () => {
            expect(scratch.entries()).toEqual(['asset']);
        });
    });

    describe('given a uv step fails', () => {
        let runner: FakeCommandRunner;
        let exitCode: number;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUv(INSTALL_WHEELS_STEP);
            exitCode = runWith(runner);
        });

        it('exits with status 1 instead of throwing', () => {
            expect(exitCode).toBe(1);
        });

        it('reports the failing command line and the uv output', () => {
            const reported = writtenTo(standardError);

            expect(reported).toContain('uv pip install --require-hashes --no-deps');
            expect(reported).toContain(FAILING_STEP_OUTPUT);
        });

        it('reports no size', () => {
            expect(writtenTo(standardOutput)).toBe('');
        });
    });

    describe('given the bundle cannot be measured', () => {
        it('exits with status 1 and reports why', () => {
            const exitCode = runWith(FakeCommandRunner.simulatingUv(), new UnmeasurableBundle());

            expect(exitCode).toBe(1);
            expect(writtenTo(standardError)).toContain(MEASUREMENT_FAILURE_MESSAGE);
        });
    });

    describe('given a bundle directory from an earlier run', () => {
        it('bundles into an empty directory', () => {
            scratch.write('asset/stale/old.py', 'stale');
            scratch.write('asset/requirements.txt', 'stale==0.0.1\n');

            runWith(FakeCommandRunner.simulatingUv());

            expect(scratch.files().filter((file) => file.includes('stale'))).toEqual([]);
        });
    });

    describe('given a bundle directory whose parents do not exist yet', () => {
        it('creates them and bundles', () => {
            const nestedDirectory = scratch.resolve('cdk.out', 'bundle-check', 'asset');

            const exitCode = runWith(FakeCommandRunner.simulatingUv(), undefined, nestedDirectory);

            expect(exitCode).toBe(0);
            expect(new BundleSizeCheck().measure(nestedDirectory)).toBeGreaterThan(0);
        });
    });

    describe('given the pinned uv reports another version than the pinned one', () => {
        it('exits with status 1 and reports the version it found', () => {
            const exitCode = runWith(FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: 'uv 0.11.30' }));

            expect(exitCode).toBe(1);
            expect(writtenTo(standardError)).toContain('uv 0.11.30');
        });
    });

    describe('the build path gate', () => {
        function runWithInstalled(installedFiles: InstalledFiles): number {
            return runWith(FakeCommandRunner.simulatingUvWith({ installedFiles }));
        }

        function pathLeakingInto(...relativePaths: string[]): InstalledFiles {
            return Object.fromEntries(relativePaths.map((relativePath) => [relativePath, `{"url": "file://${workspace.root}/src/code/lambda/crawlio"}`]));
        }

        function passingLinesOf(stream: jest.SpiedFunction<typeof process.stdout.write>): string[] {
            return writtenTo(stream)
                .split('\n')
                .filter((line) => line !== '' && !KNOWN_REPORT_LINES.test(line));
        }

        describe('given a bundle that holds no path of the workspace', () => {
            let exitCode: number;

            beforeEach(() => {
                exitCode = runWithInstalled({});
            });

            it('exits with status 0', () => {
                expect(exitCode).toBe(0);
            });

            it('prints a line saying that the bundle holds no build path', () => {
                expect(passingLinesOf(standardOutput).filter((line) => /path/i.test(line))).not.toEqual([]);
            });

            it('writes nothing to standard error', () => {
                expect(writtenTo(standardError)).toBe('');
            });
        });

        describe('given a file that records where the workspace was', () => {
            let exitCode: number;

            beforeEach(() => {
                exitCode = runWithInstalled(pathLeakingInto(DIRECT_URL_FILE));
            });

            it('exits with status 1', () => {
                expect(exitCode).toBe(1);
            });

            it('names the file relative to the bundle directory', () => {
                const reported = writtenTo(standardError);

                expect(reported).toContain(DIRECT_URL_FILE);
                expect(reported).not.toContain(scratch.resolve('asset', DIRECT_URL_FILE));
            });

            it('names the path that it found', () => {
                expect(writtenTo(standardError)).toContain(workspace.root);
            });

            it('does not name the files that hold no path', () => {
                expect(writtenTo(standardError)).not.toContain('boto3');
            });

            it('does not print the line that says that the bundle holds no build path', () => {
                expect(passingLinesOf(standardOutput).filter((line) => /\bno\b.*path/i.test(line))).toEqual([]);
            });
        });

        describe('given several files deep in the bundle that record where the workspace was', () => {
            const leakingFiles = ['crawlio-0.1.0.dist-info/RECORD', 'pkg/deeper/still/config.json', 'top.txt'];

            it('names every one of them', () => {
                runWithInstalled(pathLeakingInto(...leakingFiles));

                const reported = writtenTo(standardError);
                expect(leakingFiles.filter((file) => !reported.includes(file))).toEqual([]);
            });

            it('exits with status 1', () => {
                expect(runWithInstalled(pathLeakingInto(...leakingFiles))).toBe(1);
            });
        });

        describe('given a binary file that holds the path of the workspace', () => {
            it('names it', () => {
                const binaryFile = 'native/module.so';
                const content = Buffer.concat([Buffer.from([0, 1, 2, 0, 255]), Buffer.from(workspace.root), Buffer.from([0, 0, 7])]);

                const exitCode = runWithInstalled({ [binaryFile]: content });

                expect(exitCode).toBe(1);
                expect(writtenTo(standardError)).toContain(binaryFile);
            });
        });

        describe.each(CHUNK_BOUNDARIES)('given a large file whose path of the workspace straddles the byte %d', (boundary) => {
            it('names it', () => {
                const largeFile = 'native/large.bin';
                const pathBytes = Buffer.from(workspace.root);
                const content = Buffer.alloc(boundary + MEBIBYTE, 1);
                pathBytes.copy(content, boundary - Math.floor(pathBytes.length / 2));

                const exitCode = runWithInstalled({ [largeFile]: content });

                expect(exitCode).toBe(1);
                expect(writtenTo(standardError)).toContain(largeFile);
            });
        });

        describe('given a path of the workspace that appears as a prefix of a longer path', () => {
            it('names the file', () => {
                const exitCode = runWithInstalled({ 'notes.txt': `${workspace.root}-sibling/src` });

                expect(exitCode).toBe(1);
                expect(writtenTo(standardError)).toContain('notes.txt');
            });
        });

        describe('given a path that is only the start of the path of the workspace', () => {
            it('exits with status 0', () => {
                const exitCode = runWithInstalled({ 'notes.txt': workspace.root.slice(0, -1) });

                expect(exitCode).toBe(0);
            });
        });

        describe('given a workspace root relative to the working directory', () => {
            it('looks for the absolute path of the workspace', () => {
                spawnSyncMock.mockImplementation(spawnSyncDelegatingTo(FakeCommandRunner.simulatingUvWith({ installedFiles: pathLeakingInto(DIRECT_URL_FILE) })));

                const exitCode = new BundleCheck(relative(process.cwd(), workspace.root), bundleDirectory).run();

                expect(exitCode).toBe(1);
                expect(writtenTo(standardError)).toContain(DIRECT_URL_FILE);
            });
        });

        describe('given a bundle over the limit that is also free of paths', () => {
            it('still exits with status 1 for the size', () => {
                const exitCode = runWith(FakeCommandRunner.simulatingUv(), new BundleSizeCheck(1));

                expect(exitCode).toBe(1);
                expect(writtenTo(standardError)).toContain('over the limit');
            });
        });
    });
});
