import { resolve } from 'path';
import { DependabotConfiguration } from './support/DependabotConfiguration';

const REPOSITORY_ROOT = resolve(__dirname, '..', '..', '..');
const BUNDLING_IMAGE_DOCKERFILE = 'src/iac/bundling/Dockerfile';

function configurationWith(...updateLines: string[]): DependabotConfiguration {
    return new DependabotConfiguration(REPOSITORY_ROOT, ['version: 2', '', 'updates:', ...updateLines, 'registries:', '  example:', '    type: docker-registry'].join('\n'));
}

describe('the Dependabot configuration of the bundling builder image', () => {
    it('declares exactly one docker entry', () => {
        expect(DependabotConfiguration.read(REPOSITORY_ROOT).dockerEntryCountProblems()).toEqual([]);
    });

    it('points the docker entry at the directory holding the bundling builder image Dockerfile', () => {
        expect(DependabotConfiguration.read(REPOSITORY_ROOT).dockerDirectoryProblems(BUNDLING_IMAGE_DOCKERFILE)).toEqual([]);
    });
});

describe('reading docker entries from Dependabot configuration text', () => {
    it('finds the docker entry among other ecosystems, nested lists and quoted values', () => {
        const configuration = configurationWith(
            '  - package-ecosystem: npm',
            '    directory: /',
            '    ignore:',
            '      - dependency-name: example-package',
            '  - package-ecosystem: "docker" # builder image',
            '    directory: "/src/iac/bundling/" # beside the Dockerfile',
            '    schedule:',
            '      interval: weekly'
        );

        expect(configuration.dockerEntryCountProblems()).toEqual([]);
        expect(configuration.dockerDirectoryProblems(BUNDLING_IMAGE_DOCKERFILE)).toEqual([]);
    });

    it('finds no docker entry when only other ecosystems are declared', () => {
        const configuration = configurationWith('  - package-ecosystem: npm', '    directory: /src/iac/bundling');

        expect(configuration.dockerEntryCountProblems()).toEqual([expect.stringContaining('exactly one docker entry but has 0')]);
        expect(configuration.dockerDirectoryProblems(BUNDLING_IMAGE_DOCKERFILE)).toEqual([expect.stringContaining('has no docker entry')]);
    });

    it('counts every docker entry whichever key comes first', () => {
        const configuration = configurationWith(
            '  - package-ecosystem: docker',
            '    directory: /src/iac/bundling',
            '  - directory: /',
            '    package-ecosystem: docker'
        );

        expect(configuration.dockerEntryCountProblems()).toEqual([expect.stringContaining('exactly one docker entry but has 2')]);
    });

    it('reports a docker entry naming a directory other than the one holding the Dockerfile', () => {
        const configuration = configurationWith('  - package-ecosystem: docker', '    directory: /');

        expect(configuration.dockerDirectoryProblems(BUNDLING_IMAGE_DOCKERFILE)).toEqual([expect.stringContaining('names "/" but src/iac/bundling/Dockerfile is in "/src/iac/bundling"')]);
    });
});
