import { join } from 'path';

export interface PythonTarget {
    readonly pythonPlatform: string;
    readonly pythonVersion: string;
}

export const LAMBDA_PYTHON_TARGET: PythonTarget = { pythonPlatform: 'aarch64-manylinux_2_28', pythonVersion: '3.14' };

export const CONTAINER_WORKSPACE = '/asset-input';
export const CONTAINER_OUTPUT = '/asset-output';

export function pinnedUvPath(outputDirectory: string): string {
    return join(outputDirectory, '.uv', 'bin', 'uv');
}

export function pinnedUvRequirementsFile(outputDirectory: string): string {
    return join(outputDirectory, 'uv-requirements.txt');
}

export function lockedRequirementsFile(outputDirectory: string): string {
    return join(outputDirectory, 'requirements.txt');
}

export function pinnedUvInstallArguments(outputDirectory: string): string[] {
    return [
        'pip',
        'install',
        '--require-hashes',
        '--only-binary',
        ':all:',
        '--no-deps',
        '--target',
        join(outputDirectory, '.uv'),
        '--requirements',
        pinnedUvRequirementsFile(outputDirectory)
    ];
}

export function lockedRequirementsExportArguments(outputDirectory: string): string[] {
    return [
        'export',
        '--package',
        'crawlio',
        '--no-dev',
        '--frozen',
        '--no-emit-workspace',
        '--output-file',
        lockedRequirementsFile(outputDirectory)
    ];
}

export function dependencyInstallArguments(outputDirectory: string, { pythonPlatform, pythonVersion }: PythonTarget = LAMBDA_PYTHON_TARGET): string[] {
    return [
        'pip',
        'install',
        '--require-hashes',
        '--no-deps',
        '--only-binary',
        ':all:',
        '--python-platform',
        pythonPlatform,
        '--python-version',
        pythonVersion,
        '--target',
        outputDirectory,
        '--requirements',
        lockedRequirementsFile(outputDirectory)
    ];
}
