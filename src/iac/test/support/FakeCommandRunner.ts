import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'fs';
import { dirname, join } from 'path';
import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../../lib/BundlingToolchain';
import { CommandResult, CommandRunner } from '../../lib/UvCrossInstall';
import { isInsideScratch } from './ScratchDirectory';

export interface RecordedCommand {
    readonly command: string;
    readonly args: readonly string[];
    readonly cwd: string;
}

export interface SimulatedFailure {
    readonly position: number;
    readonly output: string;
}

export type InstalledFiles = Readonly<Record<string, string | Buffer>>;

export interface UvSimulation {
    readonly failure?: SimulatedFailure;
    readonly pinnedUvVersionOutput?: string;
    readonly installedFiles?: InstalledFiles;
}

type CommandBehaviour = (command: RecordedCommand, position: number) => CommandResult;

export const DEPENDENCY_SOURCE_FILES = [
    join('boto3', '__init__.py'),
    join('boto3', 'session', '__init__.py'),
    join('boto3', '__pycache__copy', 'keep.txt'),
    join('boto3-1.40.0.dist-info', 'METADATA')
];

export const DEPENDENCY_BYTECODE_FILES = [
    join('__pycache__', 'sitecustomize.cpython-314.pyc'),
    join('boto3', '__pycache__', '__init__.cpython-314.pyc'),
    join('boto3', 'session', '__pycache__', 'session.cpython-314.pyc')
];

export const CRAWLIO_DIST_INFO_FILES = [join('crawlio-0.1.0.dist-info', 'METADATA'), join('crawlio-0.1.0.dist-info', 'direct_url.json')];

export const PINNED_UV_FILES = [join('bin', 'uv'), join('uv', '__init__.py'), join('uv-0.11.31.dist-info', 'METADATA')];

export const INSTALL_LOCK_FILE = '.lock';
export const DEPENDENCY_CONSOLE_SCRIPT = join('bin', 'jp.py');

export const HOST_UV_VERSION_OUTPUT = 'uv 0.9.5 (host 2026-01-01)';
export const PINNED_UV_VERSION_OUTPUT = `uv ${CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion} (abc123def 2026-07-22)`;

export const SUCCESS: CommandResult = { succeeded: true, output: '' };

const HOST_UV_COMMAND = 'uv';

export class FakeCommandRunner implements CommandRunner {
    static simulatingUv(failure?: SimulatedFailure): FakeCommandRunner {
        return FakeCommandRunner.simulatingUvWith({ failure });
    }

    static simulatingUvWith({ failure, pinnedUvVersionOutput = PINNED_UV_VERSION_OUTPUT, installedFiles = {}}: UvSimulation): FakeCommandRunner {
        return new FakeCommandRunner((command, position) => {
            if (failure?.position === position) {
                return { succeeded: false, output: failure.output };
            }
            simulateUvEffects(command.args, installedFiles);

            return { succeeded: true, output: versionReportOf(command, pinnedUvVersionOutput) };
        });
    }

    static withoutUv(output: string): FakeCommandRunner {
        return new FakeCommandRunner(() => ({ succeeded: false, output }));
    }

    readonly commands: RecordedCommand[] = [];
    private readonly requirementsReadByCommand: (string | undefined)[] = [];

    constructor(private readonly behaviour: CommandBehaviour = () => SUCCESS) {}

    requirementsReadBy(position: number): string | undefined {
        return this.requirementsReadByCommand[position];
    }

    run(command: string, args: readonly string[], cwd: string): CommandResult {
        const recorded: RecordedCommand = { command, args: [...args], cwd };
        this.commands.push(recorded);
        this.requirementsReadByCommand.push(contentOfRequirements(args));

        return this.behaviour(recorded, this.commands.length - 1);
    }
}

function versionReportOf({ command, args }: RecordedCommand, pinnedUvVersionOutput: string): string {
    if (args[0] !== '--version') {
        return '';
    }

    return command === HOST_UV_COMMAND ? HOST_UV_VERSION_OUTPUT : pinnedUvVersionOutput;
}

function contentOfRequirements(args: readonly string[]): string | undefined {
    const requirementsFile = valueAfter(args, '--requirements');

    return requirementsFile !== undefined && existsSync(requirementsFile) ? readFileSync(requirementsFile, 'utf8') : undefined;
}

function simulateUvEffects(args: readonly string[], installedFiles: InstalledFiles): void {
    const outputFile = valueAfter(args, '--output-file');
    const targetDirectory = valueAfter(args, '--target');
    if (args[0] === 'export' && outputFile !== undefined) {
        writeScratchFile(outputFile, 'boto3==1.40.0\n');
    }
    if (args[0] === 'pip' && targetDirectory !== undefined) {
        simulateInstall(args, targetDirectory, installedFiles);
    }
}

function simulateInstall(args: readonly string[], targetDirectory: string, installedFiles: InstalledFiles): void {
    if (!args.includes('--requirements')) {
        writeScratchFiles(targetDirectory, [join('crawlio', '__init__.py'), ...CRAWLIO_DIST_INFO_FILES]);
        writeScratchFile(join(targetDirectory, CRAWLIO_DIST_INFO_FILES[1]), `{"url": "file://${args[args.length - 1]}"}`);

        return;
    }
    writeScratchFiles(targetDirectory, [INSTALL_LOCK_FILE]);
    if (args.includes('--python-platform')) {
        writeScratchFiles(targetDirectory, [...DEPENDENCY_SOURCE_FILES, ...DEPENDENCY_BYTECODE_FILES, DEPENDENCY_CONSOLE_SCRIPT]);
        for (const [relativePath, content] of Object.entries(installedFiles)) {
            writeScratchFile(join(targetDirectory, relativePath), content);
        }
    } else {
        writeScratchFiles(targetDirectory, PINNED_UV_FILES);
    }
}

function valueAfter(args: readonly string[], flag: string): string | undefined {
    const position = args.indexOf(flag);

    return position === -1 ? undefined : args[position + 1];
}

function writeScratchFiles(directory: string, relativePaths: readonly string[]): void {
    for (const relativePath of relativePaths) {
        writeScratchFile(join(directory, relativePath), 'content');
    }
}

function writeScratchFile(path: string, content: string | Buffer): void {
    if (!isInsideScratch(path)) {
        return;
    }
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, content);
}
