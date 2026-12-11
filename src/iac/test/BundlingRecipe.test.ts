import { homedir, tmpdir } from 'os';
import { resolve } from 'path';
import { BundlingRecipe } from '../lib/BundlingRecipe';
import { CRAWLIO_BUNDLING_TOOLCHAIN } from '../lib/BundlingToolchain';
import { DISTINCT_TOOLCHAIN, RECIPE_TOOLCHAIN_VARIANTS } from './support/ToolchainVariants';

const REPOSITORY_ROOT = resolve(__dirname, '..', '..', '..');
const BUNDLING_FLAGS = [
    '--require-hashes',
    '--only-binary',
    '--no-deps',
    '--no-dev',
    '--frozen',
    '--no-emit-workspace',
    '--python-platform',
    '--python-version',
    '--package',
    '--output-file',
    '--target',
    '--requirements',
    'crawlio',
    '__pycache__'
];

describe('BundlingRecipe', () => {
    const recipeText = new BundlingRecipe(CRAWLIO_BUNDLING_TOOLCHAIN).text;

    it.each([
        ['the uv version', CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion],
        ['the builder image reference', CRAWLIO_BUNDLING_TOOLCHAIN.builderImage],
        ['the Python version', CRAWLIO_BUNDLING_TOOLCHAIN.pythonVersion],
        ['the Python platform', CRAWLIO_BUNDLING_TOOLCHAIN.pythonPlatform],
        ['hash checking', '--require-hashes']
    ])('contains %s', (_description, fragment) => {
        expect(recipeText).toContain(fragment);
    });

    it.each(BUNDLING_FLAGS)('contains the bundling step flag or name %s', (fragment) => {
        expect(recipeText).toContain(fragment);
    });

    it('never leaves the hashes out', () => {
        expect(recipeText).not.toContain('--no-hashes');
    });

    it.each([
        ['the repository root', REPOSITORY_ROOT],
        ['the working directory', process.cwd()],
        ['the home directory', homedir()],
        ['the system temporary directory', tmpdir()]
    ])('contains no absolute path of the host such as %s', (_description, hostPath) => {
        expect(recipeText).not.toContain(hostPath);
    });

    it('is the same text whenever it is rendered', () => {
        expect(new BundlingRecipe(CRAWLIO_BUNDLING_TOOLCHAIN).text).toBe(recipeText);
    });

    describe.each(RECIPE_TOOLCHAIN_VARIANTS)('given another $description', ({ toolchain }) => {
        it('is another text', () => {
            expect(new BundlingRecipe(toolchain).text).not.toBe(recipeText);
        });
    });

    describe('given a toolchain other than the Crawlio one', () => {
        const distinctRecipeText = new BundlingRecipe(DISTINCT_TOOLCHAIN).text;

        it.each([
            ['the uv version', DISTINCT_TOOLCHAIN.uvVersion],
            ['the builder image reference', DISTINCT_TOOLCHAIN.builderImage],
            ['the Python version', DISTINCT_TOOLCHAIN.pythonVersion],
            ['the Python platform', DISTINCT_TOOLCHAIN.pythonPlatform]
        ])('contains %s of that toolchain', (_description, fragment) => {
            expect(distinctRecipeText).toContain(fragment);
        });

        it.each([
            ['the uv version', CRAWLIO_BUNDLING_TOOLCHAIN.uvVersion],
            ['the builder image reference', CRAWLIO_BUNDLING_TOOLCHAIN.builderImage],
            ['the Python platform', CRAWLIO_BUNDLING_TOOLCHAIN.pythonPlatform]
        ])('does not contain %s of the Crawlio toolchain', (_description, fragment) => {
            expect(distinctRecipeText).not.toContain(fragment);
        });
    });
});
