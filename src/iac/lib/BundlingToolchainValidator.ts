import { Architecture } from 'aws-cdk-lib/aws-lambda';
import { BundlingToolchain } from './BundlingToolchain';

const FIELD_PREFIX = 'bundlingToolchain';
const BUILDER_IMAGE_DIGEST = /@sha256:[0-9a-f]{64}$/;
const SHA256_HEX = /^[0-9a-f]{64}$/;
const UV_VERSION = /^[0-9]+\.[0-9]+\.[0-9]+$/;
const PYTHON_VERSION = /^3\.[0-9]+$/;
const GLIBC_AARCH64_PLATFORM = /^aarch64-(unknown-linux-gnu|manylinux_[0-9]+_[0-9]+)$/;
const FUNCTION_ARCHITECTURE = Architecture.ARM_64;

export class BundlingToolchainValidator {
    constructor(private readonly toolchain: BundlingToolchain) {}

    validated(): BundlingToolchain {
        this.requireBuilderImagePinnedByDigest();
        this.requireWheelHashes();
        this.requireUvVersion();
        this.requirePythonVersion();
        this.requirePythonPlatform();
        this.requireFunctionArchitecture();

        return this.toolchain;
    }

    private requireBuilderImagePinnedByDigest(): void {
        this.requireMatch('builderImage', this.toolchain.builderImage, BUILDER_IMAGE_DIGEST, 'be pinned by a digest, ending in @sha256: and 64 lowercase hexadecimal characters');
    }

    private requireWheelHashes(): void {
        const { uvWheelSha256 }: Partial<BundlingToolchain> = this.toolchain;
        if (!uvWheelSha256?.length) {
            throw new Error(`${FIELD_PREFIX}.uvWheelSha256 must hold the sha256 hash of at least one uv wheel but is ${uvWheelSha256 === undefined ? 'missing' : 'empty'}`);
        }
        uvWheelSha256.forEach((hash, position) => this.requireMatch(`uvWheelSha256[${position}]`, hash, SHA256_HEX, 'be 64 lowercase hexadecimal characters'));
    }

    private requireUvVersion(): void {
        this.requireMatch('uvVersion', this.toolchain.uvVersion, UV_VERSION, 'be three dot separated numbers as reported by uv --version, for example 0.11.31');
    }

    private requirePythonVersion(): void {
        this.requireMatch('pythonVersion', this.toolchain.pythonVersion, PYTHON_VERSION, 'be a Python 3 minor version, for example 3.14');
    }

    private requirePythonPlatform(): void {
        this.requireMatch('pythonPlatform', this.toolchain.pythonPlatform, GLIBC_AARCH64_PLATFORM, 'be a glibc linux aarch64 platform, aarch64-unknown-linux-gnu or aarch64-manylinux_<major>_<minor>, for example aarch64-manylinux_2_28');
    }

    private requireFunctionArchitecture(): void {
        const { architecture }: Partial<BundlingToolchain> = this.toolchain;
        if (architecture?.name !== FUNCTION_ARCHITECTURE.name) {
            throw new Error(`${FIELD_PREFIX}.architecture must match the ${FUNCTION_ARCHITECTURE.name} architecture of the crawlio functions but was ${architecture?.name}`);
        }
    }

    private requireMatch(field: string, value: string, pattern: RegExp, expectation: string): void {
        if (!pattern.test(value)) {
            throw new Error(`${FIELD_PREFIX}.${field} must ${expectation} but was ${JSON.stringify(value)}`);
        }
    }
}
