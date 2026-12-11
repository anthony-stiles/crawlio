import { join } from 'path';
import { BundlingToolchain } from './BundlingToolchain';

export interface UvStep {
    readonly description: string;
    readonly args: readonly string[];
}

export const UV_COMMAND = 'uv';

const CRAWLIO_PACKAGE_NAME = 'crawlio';
const PINNED_UV_REQUIREMENTS_FILE_NAME = 'uv-requirements.txt';
const PINNED_UV_DIRECTORY_NAME = '.uv';
const REQUIREMENTS_FILE_NAME = 'requirements.txt';
const INSTALL_LOCK_FILE_NAME = '.lock';
const CONSOLE_SCRIPTS_DIRECTORY_NAME = 'bin';
const WHEELS_ONLY = ['--only-binary', ':all:'];

export class UvBundlingSteps {
    constructor(
        private readonly toolchain: BundlingToolchain,
        private readonly outputDirectory: string
    ) {}

    get pinnedUvRequirementsFile(): string {
        return join(this.outputDirectory, PINNED_UV_REQUIREMENTS_FILE_NAME);
    }

    get pinnedUvExecutable(): string {
        return join(this.pinnedUvDirectory, CONSOLE_SCRIPTS_DIRECTORY_NAME, UV_COMMAND);
    }

    get requirementsFile(): string {
        return join(this.outputDirectory, REQUIREMENTS_FILE_NAME);
    }

    get pinnedUvLeftovers(): string[] {
        return [this.pinnedUvRequirementsFile, this.pinnedUvDirectory];
    }

    get dependencyLeftovers(): string[] {
        return [this.requirementsFile, join(this.outputDirectory, INSTALL_LOCK_FILE_NAME), join(this.outputDirectory, CONSOLE_SCRIPTS_DIRECTORY_NAME)];
    }

    private get pinnedUvDirectory(): string {
        return join(this.outputDirectory, PINNED_UV_DIRECTORY_NAME);
    }

    checkVersion(): UvStep {
        return { description: 'Checking the version of uv', args: ['--version']};
    }

    installPinnedUv(): UvStep {
        return {
            description: 'Installing the pinned uv',
            args: [
                'pip',
                'install',
                '--require-hashes',
                ...WHEELS_ONLY,
                '--no-deps',
                '--target',
                this.pinnedUvDirectory,
                '--requirements',
                this.pinnedUvRequirementsFile
            ]
        };
    }

    exportLockedRequirements(): UvStep {
        return {
            description: 'Exporting the locked requirements',
            args: [
                'export',
                '--package',
                CRAWLIO_PACKAGE_NAME,
                '--no-dev',
                '--frozen',
                '--no-emit-workspace',
                '--output-file',
                this.requirementsFile
            ]
        };
    }

    installDependencyWheels(): UvStep {
        return {
            description: 'Installing the dependency wheels',
            args: [
                'pip',
                'install',
                '--require-hashes',
                '--no-deps',
                ...WHEELS_ONLY,
                '--python-platform',
                this.toolchain.pythonPlatform,
                '--python-version',
                this.toolchain.pythonVersion,
                '--target',
                this.outputDirectory,
                '--requirements',
                this.requirementsFile
            ]
        };
    }
}
