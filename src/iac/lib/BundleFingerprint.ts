import { createHash, Hash } from 'crypto';
import { readFileSync } from 'fs';
import { join, relative } from 'path';
import { BundlingToolchain } from './BundlingToolchain';
import { UvWorkspace } from './UvWorkspace';

type FingerprintedInput = readonly [name: string, content: string | Buffer];

export class BundleFingerprint {
    constructor(
        private readonly workspace: UvWorkspace,
        private readonly toolchain: BundlingToolchain,
        private readonly recipeText: string
    ) {}

    digest(): string {
        const hash = createHash('sha256');
        for (const [name, content] of this.inputs()) {
            this.addFramed(hash, name);
            this.addFramed(hash, content);
        }

        return hash.digest('hex');
    }

    private inputs(): FingerprintedInput[] {
        return [...this.projectFiles(), ...this.sourceFiles(), ['recipe', this.recipeText], ...this.toolchainFields()];
    }

    private projectFiles(): FingerprintedInput[] {
        const { lockFile, rootProjectFile, crawlioProjectFile } = this.workspace;

        return [lockFile, rootProjectFile, crawlioProjectFile].map((path) => this.fileInput(path));
    }

    private sourceFiles(): FingerprintedInput[] {
        return this.workspace.crawlioSourceFiles().map((file) => this.fileInput(join(this.workspace.crawlioSourceDirectory, file)));
    }

    private fileInput(path: string): FingerprintedInput {
        return [relative(this.workspace.root, path), readFileSync(path)];
    }

    private toolchainFields(): FingerprintedInput[] {
        const { uvVersion, uvWheelSha256, builderImage, architecture, pythonVersion, pythonPlatform } = this.toolchain;

        return [
            ['toolchain.uvVersion', uvVersion],
            ['toolchain.uvWheelSha256', JSON.stringify(uvWheelSha256)],
            ['toolchain.builderImage', builderImage],
            ['toolchain.architecture', architecture.dockerPlatform],
            ['toolchain.pythonVersion', pythonVersion],
            ['toolchain.pythonPlatform', pythonPlatform]
        ];
    }

    private addFramed(hash: Hash, content: string | Buffer): void {
        const bytes = Buffer.from(content);
        hash.update(`${bytes.length}:`);
        hash.update(bytes);
    }
}
