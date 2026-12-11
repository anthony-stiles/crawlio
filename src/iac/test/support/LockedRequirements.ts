import { spawnSync } from 'child_process';
import { readdirSync } from 'fs';

export interface LockedDistribution {
    readonly name: string;
    readonly version: string;
}

const EXPORT_ARGUMENTS = ['export', '--package', 'crawlio', '--no-dev', '--frozen', '--no-emit-workspace', '--no-hashes'];
const PINNED_REQUIREMENT = /^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)/;
const DIST_INFO_DIRECTORY = /^(.+)-([^-]+)\.dist-info$/;
const NAME_SEPARATORS = /[-_.]+/g;

function normalizedName(name: string): string {
    return name.toLowerCase().replace(NAME_SEPARATORS, '-');
}

function requirementOf({ name, version }: LockedDistribution): string {
    return `${name}==${version}`;
}

export class LockedRequirements {
    static exportedFrom(workspaceRoot: string): LockedRequirements {
        const { status, stdout, stderr } = spawnSync('uv', EXPORT_ARGUMENTS, { cwd: workspaceRoot, encoding: 'utf8' });
        if (status !== 0) {
            throw new Error(`uv export failed in ${workspaceRoot}: ${stderr}`);
        }
        const distributions = stdout.split('\n').flatMap((line) => {
            const [, name, version] = PINNED_REQUIREMENT.exec(line) ?? [];

            return name === undefined ? [] : [{ name: normalizedName(name), version }];
        });
        if (distributions.length === 0) {
            throw new Error(`uv export listed no requirements in ${workspaceRoot}`);
        }

        return new LockedRequirements(distributions);
    }

    private constructor(readonly distributions: readonly LockedDistribution[]) {}

    includes(packageName: string): boolean {
        return this.distributions.some(({ name }) => name === normalizedName(packageName));
    }

    missingDistInfoIn(directory: string): string[] {
        const installed = new Set(
            readdirSync(directory, { withFileTypes: true })
                .filter((entry) => entry.isDirectory())
                .flatMap(({ name }) => {
                    const [, packageName, version] = DIST_INFO_DIRECTORY.exec(name) ?? [];

                    return packageName === undefined ? [] : [requirementOf({ name: normalizedName(packageName), version })];
                })
        );

        return this.distributions.map(requirementOf).filter((requirement) => !installed.has(requirement));
    }
}
