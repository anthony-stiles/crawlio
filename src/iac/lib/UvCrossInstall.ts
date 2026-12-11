import { ILocalBundling } from 'aws-cdk-lib';
import { spawnSync } from 'child_process';
import { writeFileSync } from 'fs';
import { BundleCleanup } from './BundleCleanup';
import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN } from './BundlingToolchain';
import { CrawlioSourceCopy } from './CrawlioSourceCopy';
import { PinnedUvRequirements } from './PinnedUvRequirements';
import { UV_COMMAND, UvBundlingSteps, UvStep } from './UvBundlingSteps';
import { UvWorkspace } from './UvWorkspace';

export interface CommandResult {
    readonly succeeded: boolean;
    readonly output: string;
    readonly exitCode?: number;
    readonly signal?: NodeJS.Signals;
}

export interface CommandRunner {
    run(command: string, args: readonly string[], cwd: string): CommandResult;
}

const OUTPUT_BUFFER_BYTES = 64 * 1024 * 1024;
const VERSION_WORD_POSITION = 1;
const WHITESPACE = /\s+/;

class SpawnedCommandRunner implements CommandRunner {
    run(command: string, args: readonly string[], cwd: string): CommandResult {
        const { status, signal, stdout, stderr, error } = spawnSync(command, [...args], { cwd, encoding: 'utf8', maxBuffer: OUTPUT_BUFFER_BYTES });
        const output = [stdout, stderr, error?.message].filter((text) => text).join('');

        return { succeeded: status === 0, output, exitCode: status ?? undefined, signal: signal ?? undefined };
    }
}

export class UvCrossInstall implements ILocalBundling {
    private readonly workspace: UvWorkspace;

    constructor(
        workspaceRoot: string,
        private readonly runner: CommandRunner = new SpawnedCommandRunner(),
        private readonly toolchain: BundlingToolchain = CRAWLIO_BUNDLING_TOOLCHAIN
    ) {
        this.workspace = new UvWorkspace(workspaceRoot);
    }

    tryBundle(outputDirectory: string): boolean {
        const steps = new UvBundlingSteps(this.toolchain, outputDirectory);
        if (!this.isUvAvailable(steps)) {
            return false;
        }
        writeFileSync(steps.pinnedUvRequirementsFile, new PinnedUvRequirements(this.toolchain).text);
        this.run(UV_COMMAND, steps.installPinnedUv());
        this.requirePinnedUvVersion(steps);
        this.run(steps.pinnedUvExecutable, steps.exportLockedRequirements());
        this.run(steps.pinnedUvExecutable, steps.installDependencyWheels());
        new CrawlioSourceCopy(this.workspace).into(outputDirectory);
        new BundleCleanup([...steps.pinnedUvLeftovers, ...steps.dependencyLeftovers]).run(outputDirectory);

        return true;
    }

    toJSON(): string {
        return UvCrossInstall.name;
    }

    private isUvAvailable(steps: UvBundlingSteps): boolean {
        return this.runner.run(UV_COMMAND, steps.checkVersion().args, this.workspace.root).succeeded;
    }

    private requirePinnedUvVersion(steps: UvBundlingSteps): void {
        const output = this.run(steps.pinnedUvExecutable, steps.checkVersion());
        const reportedVersion = output.trimStart().trimEnd().split(WHITESPACE)[VERSION_WORD_POSITION];
        if (reportedVersion !== this.toolchain.uvVersion) {
            throw new Error(`The pinned uv must be ${this.toolchain.uvVersion} but ${steps.pinnedUvExecutable} reports: ${output.trimStart().trimEnd()}`);
        }
    }

    private run(command: string, { description, args }: UvStep): string {
        const result = this.runner.run(command, args, this.workspace.root);
        if (!result.succeeded) {
            throw new Error(`${description} failed${this.terminationOf(result)}: ${[command, ...args].join(' ')}\n${result.output}`);
        }

        return result.output;
    }

    private terminationOf({ exitCode, signal }: CommandResult): string {
        if (signal !== undefined) {
            return ` with signal ${signal}`;
        }

        return exitCode === undefined ? '' : ` with exit status ${exitCode}`;
    }
}
