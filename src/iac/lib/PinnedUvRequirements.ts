import { BundlingToolchain } from './BundlingToolchain';

const CONTINUATION = ' \\\n    ';

export class PinnedUvRequirements {
    constructor(private readonly toolchain: BundlingToolchain) {}

    get text(): string {
        const requirement = `uv==${this.toolchain.uvVersion}`;
        const hashes = this.toolchain.uvWheelSha256.map((hash) => `--hash=sha256:${hash}`);

        return `${[requirement, ...hashes].join(CONTINUATION)}\n`;
    }
}
