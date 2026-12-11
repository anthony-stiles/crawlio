import { spawnSync, SpawnSyncOptions } from 'child_process';
import { existsSync, lstatSync, readdirSync, readlinkSync } from 'fs';
import { join, resolve } from 'path';
import { Code } from 'aws-cdk-lib/aws-lambda';
import { CrawlioPythonCode } from '../lib/CrawlioPythonCode';
import { describeWithDocker } from './support/DockerTests';
import { FakeCommandRunner } from './support/FakeCommandRunner';
import { LambdaCodeSynthesis } from './support/LambdaAssetSynthesis';
import { LockedRequirements } from './support/LockedRequirements';
import { LockedWheel } from './support/LockedWheel';
import { ScratchDirectory } from './support/ScratchDirectory';
import { messageThrownBy } from './support/ThrownMessage';
import { toolchainWith } from './support/ToolchainVariants';
import { UvWorkspaceCopy } from './support/UvWorkspaceCopy';

interface FailedSynthesis {
    readonly message: string;
    readonly stagedAssets: string[];
}

jest.mock('child_process', () => {
    const actual = jest.requireActual<{ spawnSync: typeof spawnSync }>('child_process');

    return {
        ...actual,
        spawnSync: jest.fn((command: string, args: readonly string[], options: SpawnSyncOptions) => {
            const isDockerRun = command === 'docker' && args[0] === 'run';

            return actual.spawnSync(command, args, isDockerRun ? { ...options, stdio: 'pipe' } : options);
        })
    };
});

const REPOSITORY_ROOT = resolve(__dirname, '..', '..', '..');
const FIFTEEN_MINUTES_IN_MILLISECONDS = 15 * 60 * 1000;
const UV_UNAVAILABLE_OUTPUT = 'uv: command not found';
const SMALL_PURE_WHEELS = ['six', 'jmespath'];
const UNMATCHED_UV_WHEEL_HASHES = ['0'.repeat(64)];
const HASH_MISMATCH = /hash mismatch/i;
const BUILDING_SUFFIX = '-building';
const EMPTY_DIRECTORY_NAME = 'empty_package';
const SYMBOLIC_LINK_NAME = 'linked_module.py';
const SYMBOLIC_LINK_TARGET = '__init__.py';

jest.setTimeout(FIFTEEN_MINUTES_IN_MILLISECONDS);

function dockerRunCount(): number {
    return jest.mocked(spawnSync).mock.calls.filter(([command, args]) => command === 'docker' && args?.[0] === 'run').length;
}

function stagedAssetsIn(outputDirectory: string): string[] {
    if (!existsSync(outputDirectory)) {
        return [];
    }

    return readdirSync(outputDirectory).filter((entry) => entry.startsWith('asset.') && !entry.endsWith(BUILDING_SUFFIX));
}

function failedSynthesisOf(outputDirectory: string, createCode: () => Code): FailedSynthesis {
    const message = messageThrownBy(() => LambdaCodeSynthesis.run(outputDirectory, createCode, {}));

    return { message, stagedAssets: stagedAssetsIn(outputDirectory) };
}

describeWithDocker('Hash enforcement while bundling the crawlio asset', () => {
    let outputs: ScratchDirectory;
    let intactWorkspace: UvWorkspaceCopy;
    let tamperedWorkspace: UvWorkspaceCopy;
    let tamperedWheel: LockedWheel;

    beforeAll(() => {
        outputs = ScratchDirectory.create('bundle-integrity');
        intactWorkspace = UvWorkspaceCopy.of(REPOSITORY_ROOT, 'integrity-intact');
        tamperedWorkspace = UvWorkspaceCopy.of(REPOSITORY_ROOT, 'integrity-tampered');
        const lockedRequirements = LockedRequirements.exportedFrom(tamperedWorkspace.root);
        tamperedWheel = LockedWheel.among(
            tamperedWorkspace.lockText,
            SMALL_PURE_WHEELS.filter((packageName) => lockedRequirements.includes(packageName))
        );
        tamperedWorkspace.replaceLock(tamperedWheel.tamperedLockText);
    });

    afterAll(() => {
        outputs.remove();
        intactWorkspace.remove();
        tamperedWorkspace.remove();
    });

    describe('given a dependency wheel whose hash in uv.lock is wrong', () => {
        describe('when uv is unavailable and Docker bundles', () => {
            let failure: FailedSynthesis;

            beforeAll(() => {
                failure = failedSynthesisOf(outputs.resolve('tampered-docker'), () =>
                    CrawlioPythonCode.fromUvWorkspace(tamperedWorkspace.root, { runner: FakeCommandRunner.withoutUv(UV_UNAVAILABLE_OUTPUT) })
                );
            });

            it('fails the Docker run', () => {
                expect(failure.message).toContain('docker exited with status');
            });

            it('reports the hash mismatch of the tampered wheel', () => {
                expect(failure.message).toMatch(HASH_MISMATCH);
                expect(failure.message).toContain(tamperedWheel.packageName);
            });

            it('stages no asset', () => {
                expect(failure.stagedAssets).toEqual([]);
            });
        });

        describe('when the local uv bundles', () => {
            let failure: FailedSynthesis;

            beforeAll(() => {
                jest.mocked(spawnSync).mockClear();
                failure = failedSynthesisOf(outputs.resolve('tampered-local'), () => CrawlioPythonCode.fromUvWorkspace(tamperedWorkspace.root));
            });

            it('fails while installing the dependency wheels', () => {
                expect(failure.message).toContain('Installing the dependency wheels failed');
            });

            it('reports the hash mismatch of the tampered wheel', () => {
                expect(failure.message).toMatch(HASH_MISMATCH);
                expect(failure.message).toContain(tamperedWheel.packageName);
            });

            it('does not fall back to Docker', () => {
                expect(dockerRunCount()).toBe(0);
            });

            it('stages no asset', () => {
                expect(failure.stagedAssets).toEqual([]);
            });
        });
    });

    describe('given uv wheel hashes that no published uv wheel matches', () => {
        let failure: FailedSynthesis;

        beforeAll(() => {
            jest.mocked(spawnSync).mockClear();
            failure = failedSynthesisOf(outputs.resolve('wrong-uv-hashes'), () =>
                CrawlioPythonCode.fromUvWorkspace(intactWorkspace.root, { bundlingToolchain: toolchainWith({ uvWheelSha256: UNMATCHED_UV_WHEEL_HASHES }) })
            );
        });

        it('fails while installing the pinned uv', () => {
            expect(failure.message).toContain('Installing the pinned uv failed');
        });

        it('reports a hash error', () => {
            expect(failure.message).toMatch(HASH_MISMATCH);
        });

        it('does not fall back to Docker', () => {
            expect(dockerRunCount()).toBe(0);
        });

        it('stages no asset', () => {
            expect(failure.stagedAssets).toEqual([]);
        });
    });

    describe('given crawlio sources holding an empty directory and a symbolic link', () => {
        let quirkySources: UvWorkspaceCopy;
        let stagedCrawlio: string;

        beforeAll(() => {
            quirkySources = UvWorkspaceCopy.of(REPOSITORY_ROOT, 'integrity-quirky');
            quirkySources.addEmptyCrawlioDirectory(EMPTY_DIRECTORY_NAME);
            quirkySources.addCrawlioSymbolicLink(SYMBOLIC_LINK_NAME, SYMBOLIC_LINK_TARGET);
            const synthesis = LambdaCodeSynthesis.run(
                outputs.resolve('quirky'),
                () => CrawlioPythonCode.fromUvWorkspace(quirkySources.root, { runner: FakeCommandRunner.withoutUv(UV_UNAVAILABLE_OUTPUT) }),
                {}
            );
            stagedCrawlio = join(synthesis.assetSourcePath, 'crawlio');
        });

        afterAll(() => {
            quirkySources.remove();
        });

        it('bundles through Docker', () => {
            expect(existsSync(join(stagedCrawlio, SYMBOLIC_LINK_TARGET))).toBe(true);
        });

        it('keeps the empty directory empty', () => {
            const emptyDirectory = join(stagedCrawlio, EMPTY_DIRECTORY_NAME);

            expect(lstatSync(emptyDirectory).isDirectory()).toBe(true);
            expect(readdirSync(emptyDirectory)).toEqual([]);
        });

        it('keeps the symbolic link a link to the same relative target', () => {
            const link = join(stagedCrawlio, SYMBOLIC_LINK_NAME);

            expect(lstatSync(link).isSymbolicLink()).toBe(true);
            expect(readlinkSync(link)).toBe(SYMBOLIC_LINK_TARGET);
        });

        it('copies the other crawlio sources beside them', () => {
            expect(existsSync(join(stagedCrawlio, 'handlers', '__init__.py'))).toBe(true);
        });
    });
});
