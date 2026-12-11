import { join } from 'path';
import { BundlingToolchain } from './BundlingToolchain';
import { DockerBundlingScript } from './DockerBundlingScript';
import { UV_COMMAND, UvBundlingSteps, UvStep } from './UvBundlingSteps';
import { BYTECODE_DIRECTORY_NAME, CRAWLIO_MODULE_NAME, CRAWLIO_SOURCE_PATH } from './UvWorkspace';

const WORKSPACE_PLACEHOLDER = '<workspace>';
const OUTPUT_PLACEHOLDER = '<output>';

export class BundlingRecipe {
    private readonly steps: UvBundlingSteps;

    constructor(private readonly toolchain: BundlingToolchain) {
        this.steps = new UvBundlingSteps(toolchain, OUTPUT_PLACEHOLDER);
    }

    get text(): string {
        return [...this.localLines(), '', ...this.dockerLines()].join('\n');
    }

    private localLines(): string[] {
        const pinnedUv = this.steps.pinnedUvExecutable;

        return [
            `Local bundling in ${WORKSPACE_PLACEHOLDER} into ${OUTPUT_PLACEHOLDER}, using the uv on the PATH only to install the pinned uv:`,
            this.commandLine(UV_COMMAND, this.steps.checkVersion()),
            `Write ${this.steps.pinnedUvRequirementsFile}: uv==${this.toolchain.uvVersion} with the sha256 hash of each of its wheels`,
            this.commandLine(UV_COMMAND, this.steps.installPinnedUv()),
            `${this.commandLine(pinnedUv, this.steps.checkVersion())} must report ${this.toolchain.uvVersion}`,
            this.commandLine(pinnedUv, this.steps.exportLockedRequirements()),
            this.commandLine(pinnedUv, this.steps.installDependencyWheels()),
            `Copy ${join(WORKSPACE_PLACEHOLDER, CRAWLIO_SOURCE_PATH)} to ${join(OUTPUT_PLACEHOLDER, CRAWLIO_MODULE_NAME)} without ${BYTECODE_DIRECTORY_NAME}`,
            `Remove ${[...this.steps.pinnedUvLeftovers, ...this.steps.dependencyLeftovers].join(' ')} and every ${BYTECODE_DIRECTORY_NAME} directory`
        ];
    }

    private dockerLines(): string[] {
        const { builderImage, architecture } = this.toolchain;

        return [
            `Docker bundling in the builder image ${builderImage} for ${architecture.dockerPlatform}, running bash -c:`,
            new DockerBundlingScript(this.toolchain).render()
        ];
    }

    private commandLine(command: string, { description, args }: UvStep): string {
        return `${description}: ${[command, ...args].join(' ')}`;
    }
}
