import { Architecture } from 'aws-cdk-lib/aws-lambda';
import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN, CrawlioPythonCode } from '../lib';
import { FakeCommandRunner } from './support/FakeCommandRunner';
import { messageThrownBy } from './support/ThrownMessage';
import { MIRROR_TOOLCHAIN, toolchainWith } from './support/ToolchainVariants';
import { UvWorkspaceFixture } from './support/UvWorkspaceFixture';

interface InvalidToolchain {
    readonly description: string;
    readonly toolchain: BundlingToolchain;
    readonly fieldPath: string;
    readonly offendingValue: string;
}

interface ValidToolchain {
    readonly description: string;
    readonly toolchain: BundlingToolchain;
}

interface Entrypoint {
    readonly name: string;
    readonly invoke: (workspaceRoot: string, toolchain: BundlingToolchain, runner: FakeCommandRunner) => unknown;
}

const IMAGE_REPOSITORY = 'registry.example.invalid/mirror/astral-sh/uv:0.11.31-python3.14-trixie-slim';
const DIGEST = 'c'.repeat(64);
const VALID_HASH = 'd'.repeat(64);
const EMPTY_VALUE_MENTION = /""|''|empty/i;
const SPECIAL_REGEXP_CHARACTERS = /[.*+?^${}()|[\]\\]/g;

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

function builderImageCase(description: string, builderImage: string): InvalidToolchain {
    return { description, toolchain: toolchainWith({ builderImage }), fieldPath: 'bundlingToolchain.builderImage', offendingValue: builderImage };
}

function uvVersionCase(description: string, uvVersion: string): InvalidToolchain {
    return { description, toolchain: toolchainWith({ uvVersion }), fieldPath: 'bundlingToolchain.uvVersion', offendingValue: uvVersion };
}

function pythonVersionCase(description: string, pythonVersion: string): InvalidToolchain {
    return { description, toolchain: toolchainWith({ pythonVersion }), fieldPath: 'bundlingToolchain.pythonVersion', offendingValue: pythonVersion };
}

function pythonPlatformCase(description: string, pythonPlatform: string): InvalidToolchain {
    return { description, toolchain: toolchainWith({ pythonPlatform }), fieldPath: 'bundlingToolchain.pythonPlatform', offendingValue: pythonPlatform };
}

function wheelHashCase(description: string, badHash: string, position: number): InvalidToolchain {
    const uvWheelSha256 = [VALID_HASH, VALID_HASH, VALID_HASH, VALID_HASH, VALID_HASH].map((hash, index) => (index === position ? badHash : hash));

    return { description, toolchain: toolchainWith({ uvWheelSha256 }), fieldPath: `bundlingToolchain.uvWheelSha256[${position}]`, offendingValue: badHash };
}

function validCase(description: string, changes: Partial<BundlingToolchain>): ValidToolchain {
    return { description, toolchain: toolchainWith(changes) };
}

function mentionPatternOf(value: string): RegExp {
    if (value === '') {
        return EMPTY_VALUE_MENTION;
    }
    const alternatives = [value, JSON.stringify(value)].map((alternative) => alternative.replace(SPECIAL_REGEXP_CHARACTERS, '\\$&'));

    return new RegExp(alternatives.join('|'));
}

const INVALID_TOOLCHAINS: readonly InvalidToolchain[] = [
    builderImageCase('a builder image with a tag but no digest', IMAGE_REPOSITORY),
    builderImageCase('a builder image digest of 63 hex characters', `${IMAGE_REPOSITORY}@sha256:${'c'.repeat(63)}`),
    builderImageCase('a builder image digest of 65 hex characters', `${IMAGE_REPOSITORY}@sha256:${'c'.repeat(65)}`),
    builderImageCase('a builder image digest in uppercase hex', `${IMAGE_REPOSITORY}@sha256:${'C'.repeat(64)}`),
    builderImageCase('a builder image digest with a sha512 algorithm', `${IMAGE_REPOSITORY}@sha512:${DIGEST}`),
    builderImageCase('a builder image digest in the middle of the reference', `registry.example.invalid/mirror/uv@sha256:${DIGEST}:0.11.31`),
    builderImageCase('a builder image digest followed by a newline', `${IMAGE_REPOSITORY}@sha256:${DIGEST}\n`),
    builderImageCase('a builder image digest of non-hex characters', `${IMAGE_REPOSITORY}@sha256:${'z'.repeat(64)}`),
    builderImageCase('an empty builder image', ''),
    wheelHashCase('a uv wheel hash of 63 hex characters', 'd'.repeat(63), 2),
    wheelHashCase('a uv wheel hash of 65 hex characters', 'd'.repeat(65), 2),
    wheelHashCase('a uv wheel hash in uppercase hex', 'D'.repeat(64), 2),
    wheelHashCase('an empty uv wheel hash', '', 2),
    wheelHashCase('a uv wheel hash of non-hex characters', 'g'.repeat(64), 2),
    wheelHashCase('a uv wheel hash with an algorithm prefix', `sha256:${VALID_HASH}`, 2),
    wheelHashCase('a bad first uv wheel hash', 'd'.repeat(63), 0),
    wheelHashCase('a bad last uv wheel hash', 'd'.repeat(63), 4),
    uvVersionCase('a uv version that smuggles in a requirements option', '0.11.31 --index-url x'),
    uvVersionCase('a uv version that smuggles in a second requirements line', '0.11.31\n--index-url https://example.invalid'),
    uvVersionCase('a uv version of latest', 'latest'),
    uvVersionCase('an empty uv version', ''),
    uvVersionCase('a uv version of a single number', '1'),
    uvVersionCase('a uv version of two numbers', '0.11'),
    uvVersionCase('a uv version of four numbers', '1.2.3.4'),
    uvVersionCase('a uv version of five numbers', '1.2.3.4.5'),
    uvVersionCase('a uv version with a release candidate suffix', '0.11.31rc1'),
    uvVersionCase('a uv version with a v prefix', 'v0.11.31'),
    uvVersionCase('a uv version followed by a newline', '0.11.31\n'),
    pythonVersionCase('a Python version of a single number', '3'),
    pythonVersionCase('a Python version with a patch number', '3.14.1'),
    pythonVersionCase('a Python 4 version', '4.0'),
    pythonVersionCase('a Python 2 version', '2.7'),
    pythonVersionCase('a Python version with a trailing dot', '3.'),
    pythonVersionCase('a Python version with a prefix', 'python3.14'),
    pythonVersionCase('a Python version with a letter as minor', '3.x'),
    pythonVersionCase('an empty Python version', ''),
    pythonPlatformCase('a Python platform with a shell command', 'x; rm -rf /'),
    pythonPlatformCase('a Python platform with a command substitution', '$(touch x)'),
    pythonPlatformCase('a Python platform with a backtick command', 'aarch64`id`'),
    pythonPlatformCase('a Python platform with a space', 'aarch64 manylinux_2_28'),
    pythonPlatformCase('a Python platform that looks like an option', '-flag'),
    pythonPlatformCase('a Python platform in uppercase', 'AARCH64-manylinux_2_28'),
    pythonPlatformCase('a Python platform starting with an underscore', '_aarch64'),
    pythonPlatformCase('a Python platform followed by a newline', 'aarch64-manylinux_2_28\n'),
    pythonPlatformCase('an empty Python platform', ''),
    pythonPlatformCase('a musl Python platform', 'aarch64-unknown-linux-musl'),
    {
        description: 'the x86_64 architecture',
        toolchain: toolchainWith({ architecture: Architecture.X86_64 }),
        fieldPath: 'bundlingToolchain.architecture',
        offendingValue: Architecture.X86_64.name
    }
];

const VALID_TOOLCHAINS: readonly ValidToolchain[] = [
    { description: 'the default toolchain', toolchain: CRAWLIO_BUNDLING_TOOLCHAIN },
    { description: 'a mirror toolchain', toolchain: MIRROR_TOOLCHAIN },
    validCase('a builder image with only a digest', { builderImage: `registry.example.invalid/uv@sha256:${DIGEST}` }),
    validCase('a builder image with a registry port, a tag and a digest', { builderImage: `registry.example.invalid:5000/mirror/uv:0.11.31@sha256:${DIGEST}` }),
    validCase('a single uv wheel hash', { uvWheelSha256: [VALID_HASH]}),
    validCase('Python 3.9', { pythonVersion: '3.9' }),
    validCase('Python 3.15', { pythonVersion: '3.15' })
];

describe('the validation of a bundling toolchain', () => {
    let workspace: UvWorkspaceFixture;
    let runner: FakeCommandRunner;

    beforeEach(() => {
        workspace = UvWorkspaceFixture.create('toolchain-validation');
        runner = FakeCommandRunner.simulatingUv();
    });

    afterEach(() => {
        workspace.remove();
    });

    describe.each(ENTRYPOINTS)('given $name', ({ invoke }) => {
        describe.each(INVALID_TOOLCHAINS)('given $description', ({ toolchain, fieldPath, offendingValue }) => {
            let message: string;

            beforeEach(() => {
                message = messageThrownBy(() => invoke(workspace.root, toolchain, runner));
            });

            it('names the field of the toolchain', () => {
                expect(message).toContain(fieldPath);
            });

            it('names the offending value', () => {
                expect(message).toMatch(mentionPatternOf(offendingValue));
            });

            it('runs no command before failing', () => {
                expect(runner.commands).toEqual([]);
            });
        });

        describe('given a toolchain without wheel hashes', () => {
            let message: string;

            beforeEach(() => {
                message = messageThrownBy(() => invoke(workspace.root, toolchainWith({ uvWheelSha256: []}), runner));
            });

            it('names the wheel hashes of the toolchain', () => {
                expect(message).toContain('bundlingToolchain.uvWheelSha256');
                expect(message).toMatch(/hash/i);
            });

            it('runs no command before failing', () => {
                expect(runner.commands).toEqual([]);
            });
        });

        describe('given the x86_64 architecture', () => {
            let message: string;

            beforeEach(() => {
                message = messageThrownBy(() => invoke(workspace.root, toolchainWith({ architecture: Architecture.X86_64 }), runner));
            });

            it('says the architecture must match the arm64 functions', () => {
                expect(message).toMatch(/must match/i);
                expect(message).toMatch(/arm64/i);
            });
        });

        describe.each(VALID_TOOLCHAINS)('given $description', ({ toolchain }) => {
            it('accepts it', () => {
                expect(() => invoke(workspace.root, toolchain, runner)).not.toThrow();
            });

            it('runs no command while accepting it', () => {
                invoke(workspace.root, toolchain, runner);

                expect(runner.commands).toEqual([]);
            });
        });
    });
});
