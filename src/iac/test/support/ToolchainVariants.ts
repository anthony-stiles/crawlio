import { Architecture } from 'aws-cdk-lib/aws-lambda';
import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN } from '../../lib/BundlingToolchain';

export interface ToolchainVariant {
    readonly description: string;
    readonly toolchain: BundlingToolchain;
}

const OTHER_SHA256 = 'f'.repeat(64);
const IMAGE_DIGEST = /sha256:[0-9a-f]{64}$/;

export const DISTINCT_TOOLCHAIN: BundlingToolchain = {
    uvVersion: '7.8.9',
    uvWheelSha256: ['a'.repeat(64), 'b'.repeat(64)],
    builderImage: `example.invalid/builder:7.8.9-python3.99@sha256:${'c'.repeat(64)}`,
    architecture: Architecture.X86_64,
    pythonVersion: '3.99',
    pythonPlatform: 'riscv64-manylinux_9_9'
};

export function toolchainWith(changes: Partial<BundlingToolchain>): BundlingToolchain {
    return { ...CRAWLIO_BUNDLING_TOOLCHAIN, ...changes };
}

const [, ...otherWheelSha256] = CRAWLIO_BUNDLING_TOOLCHAIN.uvWheelSha256;

export const UV_VERSION_VARIANT: ToolchainVariant = { description: 'the uv version', toolchain: toolchainWith({ uvVersion: '0.11.32' }) };

export const BUILDER_IMAGE_VARIANT: ToolchainVariant = {
    description: 'the builder image digest',
    toolchain: toolchainWith({ builderImage: CRAWLIO_BUNDLING_TOOLCHAIN.builderImage.replace(IMAGE_DIGEST, `sha256:${OTHER_SHA256}`) })
};

export const PYTHON_VERSION_VARIANT: ToolchainVariant = { description: 'the Python version', toolchain: toolchainWith({ pythonVersion: '3.15' }) };

export const PYTHON_PLATFORM_VARIANT: ToolchainVariant = {
    description: 'the Python platform',
    toolchain: toolchainWith({ pythonPlatform: 'aarch64-manylinux_2_34' })
};

export const UV_WHEEL_HASH_VARIANT: ToolchainVariant = {
    description: 'a uv wheel hash',
    toolchain: toolchainWith({ uvWheelSha256: [OTHER_SHA256, ...otherWheelSha256]})
};

export const ARCHITECTURE_VARIANT: ToolchainVariant = { description: 'the architecture', toolchain: toolchainWith({ architecture: Architecture.X86_64 }) };

export const SWAPPED_PYTHON_FIELDS_VARIANT: ToolchainVariant = {
    description: 'the Python version and platform swapped',
    toolchain: toolchainWith({ pythonVersion: CRAWLIO_BUNDLING_TOOLCHAIN.pythonPlatform, pythonPlatform: CRAWLIO_BUNDLING_TOOLCHAIN.pythonVersion })
};

export const RECIPE_TOOLCHAIN_VARIANTS: readonly ToolchainVariant[] = [UV_VERSION_VARIANT, BUILDER_IMAGE_VARIANT, PYTHON_VERSION_VARIANT, PYTHON_PLATFORM_VARIANT];

export const FINGERPRINTED_TOOLCHAIN_VARIANTS: readonly ToolchainVariant[] = [
    ...RECIPE_TOOLCHAIN_VARIANTS,
    UV_WHEEL_HASH_VARIANT,
    ARCHITECTURE_VARIANT
];

export const ARM64_TOOLCHAIN_VARIANTS: readonly ToolchainVariant[] = FINGERPRINTED_TOOLCHAIN_VARIANTS.filter(
    ({ toolchain }) => toolchain.architecture === Architecture.ARM_64
);

export const MIRROR_TOOLCHAIN: BundlingToolchain = {
    uvVersion: '0.11.32',
    uvWheelSha256: ['a'.repeat(64), 'b'.repeat(64)],
    builderImage: `registry.example.invalid/mirror/astral-sh/uv:0.11.32-python3.15-trixie-slim@sha256:${'c'.repeat(64)}`,
    architecture: Architecture.ARM_64,
    pythonVersion: '3.15',
    pythonPlatform: 'aarch64-manylinux_2_34'
};
