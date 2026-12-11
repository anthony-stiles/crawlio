import { BundlingOptions } from 'aws-cdk-lib';
import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN, CrawlioPythonCode, CrawlioPythonCodeOptions } from '../lib';
import { CRAWLIO_BUNDLING_TOOLCHAIN as DEFAULT_TOOLCHAIN } from '../lib/BundlingToolchain';
import { CONTAINER_OUTPUT, dependencyInstallArguments } from './support/BundlingCommandLines';
import { bundlingScriptOf, ContainerScript, containsInOrder } from './support/ContainerScript';
import { FakeCommandRunner } from './support/FakeCommandRunner';
import { LambdaCodeSynthesis } from './support/LambdaAssetSynthesis';
import { ScratchDirectory } from './support/ScratchDirectory';
import { messageThrownBy } from './support/ThrownMessage';
import { ARM64_TOOLCHAIN_VARIANTS, MIRROR_TOOLCHAIN } from './support/ToolchainVariants';
import { UvWorkspaceFixture } from './support/UvWorkspaceFixture';

const MIRROR_TARGET = { pythonPlatform: MIRROR_TOOLCHAIN.pythonPlatform, pythonVersion: MIRROR_TOOLCHAIN.pythonVersion };
const HASH_OPTION = /--hash=sha256:[0-9a-f]{64}/g;
const REPORT_DETAILS = '(abc123def 2026-07-22)';

describe('the bundling toolchain of CrawlioPythonCode', () => {
    let workspace: UvWorkspaceFixture;
    let outputs: ScratchDirectory;
    let synthesisCount: number;

    function synthesizeCode(options?: CrawlioPythonCodeOptions): LambdaCodeSynthesis {
        synthesisCount += 1;

        return LambdaCodeSynthesis.run(outputs.resolve(`synthesis${synthesisCount}`), () => CrawlioPythonCode.fromUvWorkspace(workspace.root, options));
    }

    beforeEach(() => {
        workspace = UvWorkspaceFixture.create('toolchain-option');
        outputs = ScratchDirectory.create('toolchain-option-output');
        synthesisCount = 0;
    });

    afterEach(() => {
        workspace.remove();
        outputs.remove();
    });

    describe('the package index', () => {
        it('exports the default toolchain', () => {
            expect(CRAWLIO_BUNDLING_TOOLCHAIN).toBe(DEFAULT_TOOLCHAIN);
        });
    });

    describe.each([
        { description: 'no options', options: undefined },
        { description: 'an empty options object', options: {}},
        { description: 'only a runner', options: { runner: FakeCommandRunner.simulatingUv() }},
        { description: 'the default toolchain given explicitly', options: { bundlingToolchain: CRAWLIO_BUNDLING_TOOLCHAIN }}
    ])('given $description', ({ options }) => {
        it('builds in the builder image of the default toolchain', () => {
            expect(CrawlioPythonCode.bundlingOptions(workspace.root, options).image.image).toBe(DEFAULT_TOOLCHAIN.builderImage);
        });

        it('keeps the asset hash of the default toolchain', () => {
            expect(synthesizeCode(options).assetHash).toBe(synthesizeCode().assetHash);
        });
    });

    describe('given a mirror toolchain', () => {
        let runner: FakeCommandRunner;
        let options: BundlingOptions;

        beforeEach(() => {
            runner = FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: `uv ${MIRROR_TOOLCHAIN.uvVersion} ${REPORT_DETAILS}` });
            const crawlioOptions: CrawlioPythonCodeOptions = { bundlingToolchain: MIRROR_TOOLCHAIN, runner };
            options = CrawlioPythonCode.bundlingOptions(workspace.root, crawlioOptions);
        });

        it('builds in the builder image of the toolchain', () => {
            expect(options.image.image).toBe(MIRROR_TOOLCHAIN.builderImage);
        });

        it('builds for the Docker platform of the toolchain', () => {
            expect(options.platform).toBe(MIRROR_TOOLCHAIN.architecture.dockerPlatform);
        });

        describe('the Docker fallback script', () => {
            let script: ContainerScript;

            beforeEach(() => {
                script = new ContainerScript(bundlingScriptOf(options));
            });

            it('installs for the Python version and platform of the toolchain', () => {
                expect(containsInOrder(script.tokensOfCommand('uv', 'pip', 'install'), ['uv', ...dependencyInstallArguments(CONTAINER_OUTPUT, MIRROR_TARGET)])).toBe(true);
            });

            it('mentions nothing of the Python version and platform of the default toolchain', () => {
                expect(script.text).not.toContain(DEFAULT_TOOLCHAIN.pythonPlatform);
                expect(script.text).not.toContain(`--python-version ${DEFAULT_TOOLCHAIN.pythonVersion}`);
            });
        });

        describe('the local uv bundling', () => {
            let outputDirectory: string;
            let bundled: boolean | undefined;

            beforeEach(() => {
                outputDirectory = outputs.makeDirectory('mirror-bundle');
                bundled = options.local?.tryBundle(outputDirectory, options);
            });

            it('goes through every step when the pinned uv reports the version of the toolchain', () => {
                expect(bundled).toBe(true);
                expect(runner.commands).toHaveLength(5);
            });

            it('pins uv to the version and the wheel hashes of the toolchain and nothing else', () => {
                const requirements = String(runner.requirementsReadBy(1));

                expect(requirements.startsWith(`uv==${MIRROR_TOOLCHAIN.uvVersion} `)).toBe(true);
                expect(requirements.match(HASH_OPTION)).toEqual(MIRROR_TOOLCHAIN.uvWheelSha256.map((hash) => `--hash=sha256:${hash}`));
            });

            it('installs for the Python version and platform of the toolchain', () => {
                expect(runner.commands[4].args).toEqual(dependencyInstallArguments(outputDirectory, MIRROR_TARGET));
            });
        });

        describe('given the pinned uv reports the version of the default toolchain', () => {
            it('fails naming the version of the toolchain it was given', () => {
                const defaultVersionRunner = FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: `uv ${DEFAULT_TOOLCHAIN.uvVersion} ${REPORT_DETAILS}` });
                const mirrorOptions = CrawlioPythonCode.bundlingOptions(workspace.root, { bundlingToolchain: MIRROR_TOOLCHAIN, runner: defaultVersionRunner });

                const message = messageThrownBy(() => mirrorOptions.local?.tryBundle(outputs.makeDirectory('mismatch-bundle'), mirrorOptions));

                expect(message).toContain(`must be ${MIRROR_TOOLCHAIN.uvVersion}`);
            });
        });
    });

    describe('the asset hash', () => {
        it('is kept for the same toolchain', () => {
            expect(synthesizeCode({ bundlingToolchain: MIRROR_TOOLCHAIN }).assetHash).toBe(synthesizeCode({ bundlingToolchain: MIRROR_TOOLCHAIN }).assetHash);
        });

        it('is kept for another toolchain object with the same fields', () => {
            const equalToolchain: BundlingToolchain = { ...MIRROR_TOOLCHAIN, uvWheelSha256: [...MIRROR_TOOLCHAIN.uvWheelSha256]};

            expect(synthesizeCode({ bundlingToolchain: equalToolchain }).assetHash).toBe(synthesizeCode({ bundlingToolchain: MIRROR_TOOLCHAIN }).assetHash);
        });

        it('is not the one of the default toolchain given a mirror toolchain', () => {
            expect(synthesizeCode({ bundlingToolchain: MIRROR_TOOLCHAIN }).assetHash).not.toBe(synthesizeCode().assetHash);
        });

        describe.each(ARM64_TOOLCHAIN_VARIANTS)('when $description differs from the default', ({ toolchain }) => {
            it('changes the asset hash', () => {
                expect(synthesizeCode({ bundlingToolchain: toolchain }).assetHash).not.toBe(synthesizeCode().assetHash);
            });
        });
    });
});
