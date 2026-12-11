import { AssetHashType, BundlingOptions } from 'aws-cdk-lib';
import { AssetCode, Code } from 'aws-cdk-lib/aws-lambda';
import { spawnSync } from 'child_process';
import { join } from 'path';
import { BundleFingerprint } from '../lib/BundleFingerprint';
import { BundlingRecipe } from '../lib/BundlingRecipe';
import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';
import { CrawlioPythonCode } from '../lib/CrawlioPythonCode';
import { UvCrossInstall } from '../lib/UvCrossInstall';
import { UvWorkspace } from '../lib/UvWorkspace';
import {
    CONTAINER_OUTPUT,
    CONTAINER_WORKSPACE,
    dependencyInstallArguments,
    lockedRequirementsExportArguments
} from './support/BundlingCommandLines';
import { bundlingScriptOf, ContainerScript, containsInOrder } from './support/ContainerScript';
import { FakeCommandRunner } from './support/FakeCommandRunner';
import { LambdaCodeSynthesis } from './support/LambdaAssetSynthesis';
import { ScratchDirectory } from './support/ScratchDirectory';
import { messageThrownBy } from './support/ThrownMessage';
import {
    CRAWLIO_MODULE_FILE,
    CRAWLIO_PROJECT_FILE,
    CRAWLIO_SOURCE_DIRECTORY,
    ROOT_PROJECT_FILE,
    UV_LOCK_FILE,
    UvWorkspaceFixture
} from './support/UvWorkspaceFixture';

interface WorkspaceChange {
    readonly description: string;
    readonly path: string;
}

const CHANGED_CONTENT = 'changed content\n';
const CRAWLIO_SOURCE_IN_CONTAINER = `${CONTAINER_WORKSPACE}/src/code/lambda/crawlio/src/crawlio`;
const UNUSUAL_WORKSPACE_NAME = 'work space "quoted" \'single\' $HOME;&';
const IMAGE_REFERENCE = /^[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}$/;
const IMAGE_TAG = /:([^:/@]+)@sha256:/;
const LEFTOVERS_REMOVED_FROM_CONTAINER_OUTPUT = ['requirements.txt', '.lock', 'bin'];

const MISSING_WORKSPACE_FILES: readonly WorkspaceChange[] = [
    { description: 'the root pyproject.toml', path: ROOT_PROJECT_FILE },
    { description: 'the lock file', path: UV_LOCK_FILE },
    { description: 'the crawlio pyproject.toml', path: CRAWLIO_PROJECT_FILE },
    { description: 'the crawlio source directory', path: CRAWLIO_SOURCE_DIRECTORY }
];

function escapedForPattern(text: string): string {
    return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

describe('CrawlioPythonCode', () => {
    let workspace: UvWorkspaceFixture;
    let outputs: ScratchDirectory;
    let synthesisCount: number;

    function synthesizeCodeFrom(workspaceRoot: string): LambdaCodeSynthesis {
        synthesisCount += 1;

        return LambdaCodeSynthesis.run(outputs.resolve(`synthesis${synthesisCount}`), () => CrawlioPythonCode.fromUvWorkspace(workspaceRoot));
    }

    function synthesizeCode(): LambdaCodeSynthesis {
        return synthesizeCodeFrom(workspace.root);
    }

    function synthesizeReferenceCode(workspaceRoot: string, assetHash: string): LambdaCodeSynthesis {
        synthesisCount += 1;

        return LambdaCodeSynthesis.run(outputs.resolve(`synthesis${synthesisCount}`), () =>
            Code.fromAsset(workspaceRoot, {
                assetHashType: AssetHashType.CUSTOM,
                assetHash,
                bundling: CrawlioPythonCode.bundlingOptions(workspaceRoot)
            })
        );
    }

    beforeEach(() => {
        workspace = UvWorkspaceFixture.create('python-code');
        outputs = ScratchDirectory.create('python-code-output');
        synthesisCount = 0;
    });

    afterEach(() => {
        workspace.remove();
        outputs.remove();
    });

    describe('bundling options', () => {
        let options: BundlingOptions;

        beforeEach(() => {
            options = CrawlioPythonCode.bundlingOptions(workspace.root);
        });

        it('builds in the pinned builder image of the toolchain', () => {
            expect(options.image.image).toBe(CRAWLIO_BUNDLING_TOOLCHAIN.builderImage);
        });

        it('pins the builder image by digest', () => {
            expect(options.image.image).toMatch(IMAGE_REFERENCE);
        });

        it('names the uv version and the Python version of the toolchain in the builder image tag', () => {
            const [, tag = ''] = IMAGE_TAG.exec(options.image.image) ?? [];

            expect(tag).toContain(CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion);
            expect(tag).toContain(`python${CRAWLIO_BUNDLING_TOOLCHAIN.pythonVersion}`);
        });

        it('builds for linux/arm64', () => {
            expect(options.platform).toBe('linux/arm64');
        });

        it('tries the local uv cross install before Docker', () => {
            expect(options.local).toBeInstanceOf(UvCrossInstall);
        });

        it('runs the Docker fallback as one bash -c script', () => {
            expect(options.command).toEqual(['bash', '-c', expect.any(String)]);
        });

        it('serialises without the workspace path so that the asset hash does not depend on where the workspace is', () => {
            expect(JSON.stringify(options)).not.toContain(workspace.root);
        });

        it('serialises identically whichever command runner is given', () => {
            const quiet = CrawlioPythonCode.bundlingOptions(workspace.root, { runner: FakeCommandRunner.simulatingUv() });
            const failing = CrawlioPythonCode.bundlingOptions(workspace.root, { runner: FakeCommandRunner.withoutUv('uv: command not found') });

            expect(JSON.stringify(quiet)).toBe(JSON.stringify(failing));
        });

        describe('the Docker fallback script', () => {
            let script: ContainerScript;

            beforeEach(() => {
                script = new ContainerScript(bundlingScriptOf(options));
            });

            it('stops at the first failing command', () => {
                expect(script.firstLine).toBe('set -euo pipefail');
            });

            it('is valid bash', () => {
                const { status, stderr } = spawnSync('bash', ['-n', '-c', bundlingScriptOf(options)], { encoding: 'utf8' });

                expect({ status, stderr }).toEqual({ status: 0, stderr: '' });
            });

            it('never uses /tmp', () => {
                expect(script.text).not.toContain('/tmp');
            });

            it('is the same wherever the workspace lives and whatever it is called', () => {
                const unusualOptions = CrawlioPythonCode.bundlingOptions(outputs.resolve(UNUSUAL_WORKSPACE_NAME));

                expect(bundlingScriptOf(unusualOptions)).toBe(bundlingScriptOf(options));
            });

            it('exports the locked requirements with the uv of the image, keeping the hashes, into the container output', () => {
                const exportCommand = script.tokensOfCommand('uv', 'export');

                expect(containsInOrder(exportCommand, ['uv', ...lockedRequirementsExportArguments(CONTAINER_OUTPUT)])).toBe(true);
            });

            it('installs the hashed prebuilt arm64 wheels for Python 3.14 with the uv of the image, into the container output', () => {
                const installCommand = script.tokensOfCommand('uv', 'pip', 'install');

                expect(containsInOrder(installCommand, ['uv', ...dependencyInstallArguments(CONTAINER_OUTPUT)])).toBe(true);
            });

            it('requires hashes and never leaves them out', () => {
                expect(script.text).toContain('--require-hashes');
                expect(script.text).not.toContain('--no-hashes');
            });

            it('never installs uv itself', () => {
                expect(script.text).not.toMatch(/\bcurl\b|\bwget\b|install\.sh|-m pip|\.uv\b|uv==/);
                expect(script.linesContaining('pip install').every((line) => line.startsWith('uv pip install'))).toBe(true);
            });

            it('never pip installs anything from the workspace', () => {
                expect(script.linesContaining('pip install').filter((line) => line.includes(CONTAINER_WORKSPACE))).toEqual([]);
            });

            it('copies the crawlio sources into the container output', () => {
                const copyPattern = new RegExp(
                    `\\b(?:cp|rsync)\\b[^\\n]*${escapedForPattern(CRAWLIO_SOURCE_IN_CONTAINER)}/?\\.?\\s+${escapedForPattern(CONTAINER_OUTPUT)}/crawlio/?(?:\\s|$)`
                );

                expect(script.text).toMatch(copyPattern);
            });

            it.each(LEFTOVERS_REMOVED_FROM_CONTAINER_OUTPUT)('removes %s from the container output', (leftover) => {
                expect(script.text).toMatch(new RegExp(`rm -rf[^\\n]*${escapedForPattern(`${CONTAINER_OUTPUT}/${leftover}`)}(?=\\s|$)`));
            });

            it('removes every __pycache__ directory from the container output', () => {
                expect(script.text).toMatch(new RegExp(`find ${escapedForPattern(CONTAINER_OUTPUT)}[^\\n]*__pycache__`));
            });

            it('exports, installs, copies and only then cleans up', () => {
                const positions = [
                    script.positionOf(/uv export/),
                    script.positionOf(/uv pip install/),
                    script.positionOf(/\b(?:cp|rsync)\b/),
                    script.positionOf(/rm -rf/),
                    script.positionOf(/find \/asset-output/)
                ];

                expect(positions.every((position) => position >= 0)).toBe(true);
                expect(positions).toEqual([...positions].sort((first, second) => first - second));
            });
        });

        describe('given a command runner', () => {
            it('hands it and the workspace root to the local bundling', () => {
                const runner = FakeCommandRunner.simulatingUv();
                const withRunner = CrawlioPythonCode.bundlingOptions(workspace.root, { runner });

                const bundled = withRunner.local?.tryBundle(outputs.makeDirectory('local-bundle'), withRunner);

                expect(bundled).toBe(true);
                expect(runner.commands.map(({ cwd }) => cwd)).toEqual(Array(5).fill(workspace.root));
            });

            it('lets CDK fall back to Docker when uv is missing', () => {
                const runner = FakeCommandRunner.withoutUv('uv: command not found');
                const withRunner = CrawlioPythonCode.bundlingOptions(workspace.root, { runner });

                const bundled = withRunner.local?.tryBundle(outputs.makeDirectory('local-bundle'), withRunner);

                expect(bundled).toBe(false);
                expect(runner.commands).toHaveLength(1);
            });

            it('runs the same export and install locally as the Docker fallback script runs in the container', () => {
                const runner = FakeCommandRunner.simulatingUv();
                const outputDirectory = outputs.makeDirectory('parity-bundle');
                const withRunner = CrawlioPythonCode.bundlingOptions(workspace.root, { runner });
                withRunner.local?.tryBundle(outputDirectory, withRunner);
                const script = new ContainerScript(bundlingScriptOf(withRunner));
                const [exportStep, installStep] = runner.commands
                    .slice(3)
                    .map(({ args }) => args.map((arg) => arg.split(outputDirectory).join(CONTAINER_OUTPUT).split(workspace.root).join(CONTAINER_WORKSPACE)));

                expect(containsInOrder(script.tokensOfCommand('uv', 'export'), ['uv', ...exportStep])).toBe(true);
                expect(containsInOrder(script.tokensOfCommand('uv', 'pip', 'install'), ['uv', ...installStep])).toBe(true);
            });
        });
    });

    describe('code from a uv workspace', () => {
        it('is an asset code', () => {
            expect(CrawlioPythonCode.fromUvWorkspace(workspace.root)).toBeInstanceOf(AssetCode);
        });

        it('gives the function an S3 asset', () => {
            const { codeProperties, assetKey } = synthesizeCode();

            expect(assetKey).toMatch(/\.zip$/);
            expect(codeProperties.S3Bucket).toBeDefined();
            expect(codeProperties.ZipFile).toBeUndefined();
        });

        it('makes the whole workspace the asset so that Docker sees the lock file and every package', () => {
            expect(synthesizeCode().assetSourcePath).toBe(workspace.root);
        });

        it('keeps the asset hash while the workspace stays the same', () => {
            const first = synthesizeCode();
            const second = synthesizeCode();

            expect(second.assetHash).toBe(first.assetHash);
        });

        describe('the fingerprint of the bundle inputs', () => {
            function fingerprintOf(workspaceRoot: string): string {
                return new BundleFingerprint(new UvWorkspace(workspaceRoot), CRAWLIO_BUNDLING_TOOLCHAIN, new BundlingRecipe(CRAWLIO_BUNDLING_TOOLCHAIN).text).digest();
            }

            it('is the custom asset hash, so that the asset is hashed like the same asset with that fingerprint as its custom hash', () => {
                const reference = synthesizeReferenceCode(workspace.root, fingerprintOf(workspace.root));

                expect(synthesizeCode().assetHash).toBe(reference.assetHash);
            });

            it('is not just any hash: another fingerprint gives another asset hash', () => {
                const reference = synthesizeReferenceCode(workspace.root, fingerprintOf(workspace.root).split('').reverse().join(''));

                expect(synthesizeCode().assetHash).not.toBe(reference.assetHash);
            });

            it('changes the asset hash when a crawlio source file changes', () => {
                const hashBefore = synthesizeCode().assetHash;

                workspace.write(CRAWLIO_MODULE_FILE, CHANGED_CONTENT);

                expect(synthesizeCode().assetHash).not.toBe(hashBefore);
            });

            describe('given an identical workspace somewhere else', () => {
                let twin: UvWorkspaceFixture;

                beforeEach(() => {
                    twin = UvWorkspaceFixture.create('python-code-twin');
                });

                afterEach(() => {
                    twin.remove();
                });

                it('is the same, so that a cached asset is reused on another machine', () => {
                    expect(synthesizeCodeFrom(twin.root).assetHash).toBe(synthesizeCode().assetHash);
                });
            });

            describe('given a workspace directory name full of shell metacharacters', () => {
                let unusual: UvWorkspaceFixture;

                beforeEach(() => {
                    unusual = UvWorkspaceFixture.create(UNUSUAL_WORKSPACE_NAME);
                });

                afterEach(() => {
                    unusual.remove();
                });

                it('still makes the workspace the asset and fingerprints it like any other', () => {
                    const { assetSourcePath, assetHash } = synthesizeCodeFrom(unusual.root);

                    expect(assetSourcePath).toBe(unusual.root);
                    expect(assetHash).toBe(synthesizeCode().assetHash);
                });
            });
        });

        describe('given a directory without pyproject.toml', () => {
            it('refuses to build and names the directory', () => {
                workspace.delete(ROOT_PROJECT_FILE);

                expect(() => CrawlioPythonCode.fromUvWorkspace(workspace.root)).toThrow(workspace.root);
            });
        });

        describe.each(MISSING_WORKSPACE_FILES)('given a workspace without $description', ({ path }) => {
            it('refuses to build and names the missing path', () => {
                workspace.delete(path);

                expect(() => CrawlioPythonCode.fromUvWorkspace(workspace.root)).toThrow(`missing: ${path}`);
            });
        });

        describe('given a workspace without several files', () => {
            it('names every missing path', () => {
                workspace.delete(UV_LOCK_FILE);
                workspace.delete(CRAWLIO_SOURCE_DIRECTORY);

                expect(() => CrawlioPythonCode.fromUvWorkspace(workspace.root)).toThrow(`missing: ${UV_LOCK_FILE}, ${CRAWLIO_SOURCE_DIRECTORY}`);
            });
        });

        describe('given an empty directory', () => {
            it('refuses to build and names the directory and the files it lacks', () => {
                const emptyDirectory = outputs.makeDirectory('empty');

                const message = messageThrownBy(() => CrawlioPythonCode.fromUvWorkspace(emptyDirectory));

                expect(message).toContain(emptyDirectory);
                expect([ROOT_PROJECT_FILE, UV_LOCK_FILE, CRAWLIO_PROJECT_FILE, CRAWLIO_SOURCE_DIRECTORY].filter((path) => !message.includes(path))).toEqual([]);
            });
        });

        describe('given a file instead of a directory', () => {
            it('refuses to build and names the file', () => {
                const lockFile = join(workspace.root, UV_LOCK_FILE);

                expect(() => CrawlioPythonCode.fromUvWorkspace(lockFile)).toThrow(lockFile);
            });
        });

        describe('given a directory without uv.lock', () => {
            it('refuses to build and names the directory', () => {
                workspace.delete(UV_LOCK_FILE);

                expect(() => CrawlioPythonCode.fromUvWorkspace(workspace.root)).toThrow(workspace.root);
            });
        });

        describe('given a directory that does not exist', () => {
            it('refuses to build and names the directory', () => {
                const missingDirectory = outputs.resolve('noSuchWorkspace');

                expect(() => CrawlioPythonCode.fromUvWorkspace(missingDirectory)).toThrow(missingDirectory);
            });
        });
    });
});
