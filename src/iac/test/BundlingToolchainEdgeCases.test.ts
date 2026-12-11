import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN, CrawlioPythonCode, CrawlioPythonCodeOptions } from '../lib';
import { dependencyInstallArguments } from './support/BundlingCommandLines';
import { FakeCommandRunner } from './support/FakeCommandRunner';
import { LambdaCodeSynthesis } from './support/LambdaAssetSynthesis';
import { ScratchDirectory } from './support/ScratchDirectory';
import { messageThrownBy } from './support/ThrownMessage';
import { MIRROR_TOOLCHAIN, toolchainWith } from './support/ToolchainVariants';
import { UvWorkspaceFixture } from './support/UvWorkspaceFixture';

type MutableToolchain = { -readonly [Field in keyof BundlingToolchain]: BundlingToolchain[Field] };

interface Entrypoint {
    readonly name: string;
    readonly invoke: (workspaceRoot: string, toolchain: BundlingToolchain, runner: FakeCommandRunner) => unknown;
}

interface RejectedToolchain {
    readonly description: string;
    readonly toolchain: BundlingToolchain;
    readonly fieldPath: string;
    readonly offendingValue: string;
}

interface Fault {
    readonly fieldPath: string;
    readonly offendingValue: string;
}

const IMAGE_REPOSITORY = 'registry.example.invalid/mirror/astral-sh/uv:0.11.31-python3.14-trixie-slim';
const DIGEST = 'c'.repeat(64);
const VALID_HASH = 'd'.repeat(64);
const SHORT_HASH = 'd'.repeat(63);
const MALFORMED_HASH = 'not-a-hash';
const MUTATED_PLATFORM = 'AARCH64 mutated';
const HASH_OPTION = /--hash=sha256:[0-9a-f]{64}/g;
const MIRROR_TARGET = { pythonPlatform: MIRROR_TOOLCHAIN.pythonPlatform, pythonVersion: MIRROR_TOOLCHAIN.pythonVersion };

const ENTRYPOINTS: readonly Entrypoint[] = [
    {
        name: 'CrawlioPythonCode.fromUvWorkspace',
        invoke: (workspaceRoot, bundlingToolchain, runner) => CrawlioPythonCode.fromUvWorkspace(workspaceRoot, { bundlingToolchain, runner })
    },
    {
        name: 'CrawlioPythonCode.bundlingOptions',
        invoke: (workspaceRoot, bundlingToolchain, runner) => CrawlioPythonCode.bundlingOptions(workspaceRoot, { bundlingToolchain, runner })
    }
];

function wheelHashCase(description: string, badHash: string): RejectedToolchain {
    return {
        description,
        toolchain: toolchainWith({ uvWheelSha256: [VALID_HASH, badHash, VALID_HASH]}),
        fieldPath: 'bundlingToolchain.uvWheelSha256[1]',
        offendingValue: badHash
    };
}

function builderImageCase(description: string, builderImage: string): RejectedToolchain {
    return { description, toolchain: toolchainWith({ builderImage }), fieldPath: 'bundlingToolchain.builderImage', offendingValue: builderImage };
}

function uvVersionCase(description: string, uvVersion: string): RejectedToolchain {
    return { description, toolchain: toolchainWith({ uvVersion }), fieldPath: 'bundlingToolchain.uvVersion', offendingValue: uvVersion };
}

function pythonVersionCase(description: string, pythonVersion: string): RejectedToolchain {
    return { description, toolchain: toolchainWith({ pythonVersion }), fieldPath: 'bundlingToolchain.pythonVersion', offendingValue: pythonVersion };
}

function pythonPlatformCase(description: string, pythonPlatform: string): RejectedToolchain {
    return { description, toolchain: toolchainWith({ pythonPlatform }), fieldPath: 'bundlingToolchain.pythonPlatform', offendingValue: pythonPlatform };
}

function toolchainWithout(field: keyof BundlingToolchain): BundlingToolchain {
    return { ...CRAWLIO_BUNDLING_TOOLCHAIN, [field]: undefined } as unknown as BundlingToolchain;
}

function mentionsValue(message: string, value: string): boolean {
    return [value, JSON.stringify(value)].some((form) => message.includes(form));
}

const LINUX_AARCH64_PLATFORMS = ['aarch64-manylinux_2_28', 'aarch64-unknown-linux-gnu'];

const REJECTED_TOOLCHAINS: readonly RejectedToolchain[] = [
    wheelHashCase('a uv wheel hash that smuggles in a second requirement', `${VALID_HASH}\nuv==9.9.9`),
    wheelHashCase('a uv wheel hash with surrounding whitespace', ` ${VALID_HASH} `),
    builderImageCase('a builder image digest with an uppercase algorithm', `${IMAGE_REPOSITORY}@SHA256:${DIGEST}`),
    uvVersionCase('a uv version with a trailing dot', '0.11.'),
    pythonVersionCase('a Python version with trailing whitespace', '3.14 '),
    pythonPlatformCase('a Python platform for x86_64 Linux', 'x86_64-manylinux_2_28'),
    pythonPlatformCase('a Python platform for aarch64 macOS', 'aarch64-apple-darwin')
];

const SEVERAL_FAULTS: readonly Fault[] = [
    { fieldPath: 'bundlingToolchain.builderImage', offendingValue: IMAGE_REPOSITORY },
    { fieldPath: 'bundlingToolchain.uvWheelSha256[0]', offendingValue: SHORT_HASH },
    { fieldPath: 'bundlingToolchain.pythonVersion', offendingValue: 'three' }
];

const HEALTHY_FIELD_PATHS = ['bundlingToolchain.uvVersion', 'bundlingToolchain.pythonPlatform', 'bundlingToolchain.architecture'];

const FROZEN_TOOLCHAIN: BundlingToolchain = Object.freeze({
    ...MIRROR_TOOLCHAIN,
    uvWheelSha256: Object.freeze([...MIRROR_TOOLCHAIN.uvWheelSha256])
});

describe('the edge cases of a bundling toolchain', () => {
    let workspace: UvWorkspaceFixture;
    let outputs: ScratchDirectory;
    let runner: FakeCommandRunner;
    let synthesisCount: number;

    function synthesizedAssetHash(options?: CrawlioPythonCodeOptions): string {
        synthesisCount += 1;

        return LambdaCodeSynthesis.run(outputs.resolve(`synthesis${synthesisCount}`), () => CrawlioPythonCode.fromUvWorkspace(workspace.root, options)).assetHash;
    }

    beforeEach(() => {
        workspace = UvWorkspaceFixture.create('toolchain-edge');
        outputs = ScratchDirectory.create('toolchain-edge-output');
        runner = FakeCommandRunner.simulatingUv();
        synthesisCount = 0;
    });

    afterEach(() => {
        workspace.remove();
        outputs.remove();
    });

    describe.each(ENTRYPOINTS)('given $name', ({ invoke }) => {
        describe.each(REJECTED_TOOLCHAINS)('given $description', ({ toolchain, fieldPath, offendingValue }) => {
            let message: string;

            beforeEach(() => {
                message = messageThrownBy(() => invoke(workspace.root, toolchain, runner));
            });

            it('names the field of the toolchain', () => {
                expect(message).toContain(fieldPath);
            });

            it('names the offending value', () => {
                expect(mentionsValue(message, offendingValue)).toBe(true);
            });

            it('runs no command before failing', () => {
                expect(runner.commands).toEqual([]);
            });
        });

        describe.each(LINUX_AARCH64_PLATFORMS)('given the Python platform %s of the arm64 functions', (pythonPlatform) => {
            it('accepts it', () => {
                expect(() => invoke(workspace.root, toolchainWith({ pythonPlatform }), runner)).not.toThrow();
            });
        });

        describe('given a toolchain whose wheel hashes are missing altogether', () => {
            let message: string;

            beforeEach(() => {
                message = messageThrownBy(() => invoke(workspace.root, toolchainWithout('uvWheelSha256'), runner));
            });

            it('names the wheel hashes of the toolchain', () => {
                expect(message).toContain('bundlingToolchain.uvWheelSha256');
            });

            it('runs no command before failing', () => {
                expect(runner.commands).toEqual([]);
            });
        });

        describe('given a toolchain whose architecture is missing altogether', () => {
            let message: string;

            beforeEach(() => {
                message = messageThrownBy(() => invoke(workspace.root, toolchainWithout('architecture'), runner));
            });

            it('names the architecture of the toolchain', () => {
                expect(message).toContain('bundlingToolchain.architecture');
            });

            it('runs no command before failing', () => {
                expect(runner.commands).toEqual([]);
            });
        });

        describe('given a toolchain with several problems at once', () => {
            let message: string;

            beforeEach(() => {
                const toolchain = toolchainWith({ builderImage: IMAGE_REPOSITORY, uvWheelSha256: [SHORT_HASH, VALID_HASH], pythonVersion: 'three' });
                message = messageThrownBy(() => invoke(workspace.root, toolchain, runner));
            });

            it('names a faulty field together with its own offending value', () => {
                const namedFaults = SEVERAL_FAULTS.filter(({ fieldPath, offendingValue }) => message.includes(fieldPath) && mentionsValue(message, offendingValue));

                expect(namedFaults).not.toEqual([]);
            });

            it('names no field that holds a valid value', () => {
                expect(HEALTHY_FIELD_PATHS.filter((fieldPath) => message.includes(fieldPath))).toEqual([]);
            });

            it('runs no command before failing', () => {
                expect(runner.commands).toEqual([]);
            });
        });

        describe('given a toolchain that is frozen, wheel hashes included', () => {
            it('accepts it', () => {
                expect(() => invoke(workspace.root, FROZEN_TOOLCHAIN, runner)).not.toThrow();
            });
        });
    });

    describe('the default toolchain', () => {
        it('is frozen, wheel hashes included, so that no consumer can unpin it', () => {
            expect([Object.isFrozen(CRAWLIO_BUNDLING_TOOLCHAIN), Object.isFrozen(CRAWLIO_BUNDLING_TOOLCHAIN.uvWheelSha256)]).toEqual([true, true]);
        });
    });

    describe('given a toolchain that changes after the options were built', () => {
        it('still installs only the wheel hashes it validated', () => {
            const validatedHashes = ['a'.repeat(64), 'b'.repeat(64)];
            const hashes = [...validatedHashes];
            const options = CrawlioPythonCode.bundlingOptions(workspace.root, { bundlingToolchain: toolchainWith({ uvWheelSha256: hashes }), runner });
            hashes.push(MALFORMED_HASH);

            options.local?.tryBundle(outputs.makeDirectory('mutated-hashes'), options);

            const requirements = String(runner.requirementsReadBy(1));
            expect(requirements).not.toContain(MALFORMED_HASH);
            expect(requirements.match(HASH_OPTION)).toEqual(validatedHashes.map((hash) => `--hash=sha256:${hash}`));
        });

        it('still installs for the Python platform it validated', () => {
            const toolchain: MutableToolchain = { ...MIRROR_TOOLCHAIN };
            const mirrorRunner = FakeCommandRunner.simulatingUvWith({ pinnedUvVersionOutput: `uv ${MIRROR_TOOLCHAIN.uvVersion} (abc123def 2026-07-22)` });
            const options = CrawlioPythonCode.bundlingOptions(workspace.root, { bundlingToolchain: toolchain, runner: mirrorRunner });
            toolchain.pythonPlatform = MUTATED_PLATFORM;
            const outputDirectory = outputs.makeDirectory('mutated-platform');

            options.local?.tryBundle(outputDirectory, options);

            expect(mirrorRunner.commands.flatMap(({ args }) => args)).not.toContain(MUTATED_PLATFORM);
            expect(mirrorRunner.commands[4].args).toEqual(dependencyInstallArguments(outputDirectory, MIRROR_TARGET));
        });
    });

    describe('given options whose fields are explicitly undefined', () => {
        it('builds exactly like no options at all', () => {
            const explicitlyUndefined = CrawlioPythonCode.bundlingOptions(workspace.root, { bundlingToolchain: undefined, runner: undefined });

            expect(JSON.stringify(explicitlyUndefined)).toBe(JSON.stringify(CrawlioPythonCode.bundlingOptions(workspace.root)));
        });
    });

    describe('the asset hash', () => {
        it('changes when the toolchain lists one uv wheel hash fewer', () => {
            const fewerHashes = toolchainWith({ uvWheelSha256: CRAWLIO_BUNDLING_TOOLCHAIN.uvWheelSha256.slice(0, -1) });

            expect(synthesizedAssetHash({ bundlingToolchain: fewerHashes })).not.toBe(synthesizedAssetHash());
        });
    });
});
