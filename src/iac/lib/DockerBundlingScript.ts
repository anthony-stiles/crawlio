import { AssetStaging } from 'aws-cdk-lib';
import { join } from 'path';
import { BundlingToolchain } from './BundlingToolchain';
import { UV_COMMAND, UvBundlingSteps, UvStep } from './UvBundlingSteps';
import { BYTECODE_DIRECTORY_NAME, CRAWLIO_MODULE_NAME, UvWorkspace } from './UvWorkspace';

const INPUT_DIRECTORY = AssetStaging.BUNDLING_INPUT_DIR;
const OUTPUT_DIRECTORY = AssetStaging.BUNDLING_OUTPUT_DIR;
const CRAWLIO_OUTPUT_DIRECTORY = join(OUTPUT_DIRECTORY, CRAWLIO_MODULE_NAME);

export class DockerBundlingScript {
    private readonly steps: UvBundlingSteps;
    private readonly crawlioSourceDirectory = new UvWorkspace(INPUT_DIRECTORY).crawlioSourceDirectory;

    constructor(toolchain: BundlingToolchain) {
        this.steps = new UvBundlingSteps(toolchain, OUTPUT_DIRECTORY);
    }

    render(): string {
        return [
            'set -euo pipefail',
            `cd ${INPUT_DIRECTORY}`,
            this.uvCommand(this.steps.exportLockedRequirements()),
            this.uvCommand(this.steps.installDependencyWheels()),
            `mkdir -p ${CRAWLIO_OUTPUT_DIRECTORY}`,
            `cp -R ${this.crawlioSourceDirectory}/. ${CRAWLIO_OUTPUT_DIRECTORY}`,
            `rm -rf ${this.steps.dependencyLeftovers.join(' ')}`,
            `find ${OUTPUT_DIRECTORY} -type d -name ${BYTECODE_DIRECTORY_NAME} -prune -exec rm -rf {} +`
        ].join('\n');
    }

    private uvCommand({ args }: UvStep): string {
        return [UV_COMMAND, ...args, '--no-cache'].join(' ');
    }
}
