import { Architecture } from 'aws-cdk-lib/aws-lambda';
import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';

const LOWERCASE_SHA256 = /^[0-9a-f]{64}$/;
const PUBLISHED_UV_WHEEL_COUNT = 18;

describe('CRAWLIO_BUNDLING_TOOLCHAIN', () => {
    it('pins uv 0.11.31', () => {
        expect(CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion).toBe('0.11.31');
    });

    it('pins every published uv wheel by sha256, each hash once', () => {
        const hashes = CRAWLIO_BUNDLING_TOOLCHAIN.uvWheelSha256;

        expect(new Set(hashes).size).toBe(PUBLISHED_UV_WHEEL_COUNT);
        expect(hashes).toHaveLength(PUBLISHED_UV_WHEEL_COUNT);
    });

    it('writes every wheel hash as 64 lowercase hex digits', () => {
        const malformed = CRAWLIO_BUNDLING_TOOLCHAIN.uvWheelSha256.filter((hash) => !LOWERCASE_SHA256.test(hash));

        expect(malformed).toEqual([]);
    });

    it('builds in the official uv image for uv 0.11.31 and Python 3.14, pinned by digest', () => {
        expect(CRAWLIO_BUNDLING_TOOLCHAIN.builderImage).toBe(
            'ghcr.io/astral-sh/uv:0.11.31-python3.14-trixie-slim@sha256:72eb2e892abf4411f47544b41e94b2435e09644d768b9f183a366a6b46840569'
        );
    });

    it('targets arm64', () => {
        expect(CRAWLIO_BUNDLING_TOOLCHAIN.architecture).toBe(Architecture.ARM_64);
    });

    it('targets Python 3.14 wheels for aarch64 manylinux 2.28', () => {
        expect(CRAWLIO_BUNDLING_TOOLCHAIN.pythonVersion).toBe('3.14');
        expect(CRAWLIO_BUNDLING_TOOLCHAIN.pythonPlatform).toBe('aarch64-manylinux_2_28');
    });
});
