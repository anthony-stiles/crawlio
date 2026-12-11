import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';
import { DockerBundlingScript } from '../lib/DockerBundlingScript';
import { CONTAINER_OUTPUT, dependencyInstallArguments } from './support/BundlingCommandLines';
import { ContainerScript, containsInOrder } from './support/ContainerScript';
import { DISTINCT_TOOLCHAIN } from './support/ToolchainVariants';

describe('the container bundling script of a toolchain', () => {
    describe('given the Crawlio toolchain', () => {
        it('installs for the Python version and platform of the toolchain', () => {
            const script = new ContainerScript(new DockerBundlingScript(CRAWLIO_BUNDLING_TOOLCHAIN).render());

            expect(containsInOrder(script.tokensOfCommand('uv', 'pip', 'install'), ['uv', ...dependencyInstallArguments(CONTAINER_OUTPUT)])).toBe(true);
        });
    });

    describe('given a toolchain other than the Crawlio one', () => {
        let script: ContainerScript;

        beforeEach(() => {
            script = new ContainerScript(new DockerBundlingScript(DISTINCT_TOOLCHAIN).render());
        });

        it('installs for the Python version and platform of that toolchain', () => {
            const target = { pythonPlatform: DISTINCT_TOOLCHAIN.pythonPlatform, pythonVersion: DISTINCT_TOOLCHAIN.pythonVersion };

            expect(containsInOrder(script.tokensOfCommand('uv', 'pip', 'install'), ['uv', ...dependencyInstallArguments(CONTAINER_OUTPUT, target)])).toBe(true);
        });

        it('mentions nothing of the Crawlio Python platform', () => {
            expect(script.text).not.toContain(CRAWLIO_BUNDLING_TOOLCHAIN.pythonPlatform);
        });
    });
});
