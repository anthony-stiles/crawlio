import { SpawnSyncOptions, SpawnSyncReturns } from 'child_process';
import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../../lib/BundlingToolchain';
import { CommandRunner } from '../../lib/UvCrossInstall';

interface ProcessOutcome {
    readonly status?: number | null;
    readonly signal?: NodeJS.Signals | null;
    readonly stdout?: string;
    readonly stderr?: string;
    readonly error?: Error;
}

export type SpawnSyncImplementation = (command: string, args?: readonly string[], options?: SpawnSyncOptions) => SpawnSyncReturns<string>;

export function spawnedProcess({ status = 0, signal = null, stdout = '', stderr = '', error }: ProcessOutcome): SpawnSyncReturns<string> {
    return { pid: 0, output: [null, stdout, stderr], stdout, stderr, status, signal, error };
}

export function neverStartedProcess(error: Error): SpawnSyncReturns<string> {
    const processWithoutOutput: SpawnSyncReturns<string | null> = { pid: 0, output: [null, null, null], stdout: null, stderr: null, status: null, signal: null, error };

    return processWithoutOutput as SpawnSyncReturns<string>;
}

export function spawnedUvVersion(version: string = CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion): SpawnSyncReturns<string> {
    return spawnedProcess({ stdout: `uv ${version} (abc123def 2026-07-22)\n` });
}

export function spawnSyncSucceedingAsUv(pinnedUvVersion?: string): SpawnSyncImplementation {
    return (_command, args = []) => (args[0] === '--version' ? spawnedUvVersion(pinnedUvVersion) : spawnedProcess({}));
}

export function spawnSyncFailingAt(position: number, failure: SpawnSyncReturns<string>): SpawnSyncImplementation {
    const succeeding = spawnSyncSucceedingAsUv();
    let callCount = 0;

    return (command, args, options) => {
        const current = callCount;
        callCount += 1;

        return current === position ? failure : succeeding(command, args, options);
    };
}

export function spawnSyncDelegatingTo(runner: CommandRunner): SpawnSyncImplementation {
    return (command, args = [], options) => {
        const { succeeded, output } = runner.run(command, args, String(options?.cwd));

        return spawnedProcess({ status: succeeded ? 0 : 1, stderr: output });
    };
}
