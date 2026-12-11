import { existsSync, readdirSync } from 'fs';
import { join, resolve } from 'path';
import { CrawlioPythonCode } from '../lib/CrawlioPythonCode';
import { BuildPathScan } from '../scripts/BuildPathScan';
import { BundleSizeCheck } from '../scripts/BundleSizeCheck';
import { describeWithDocker } from './support/DockerTests';
import { FakeCommandRunner } from './support/FakeCommandRunner';
import { LambdaCodeSynthesis } from './support/LambdaAssetSynthesis';
import { LockedRequirements } from './support/LockedRequirements';
import { ScratchDirectory } from './support/ScratchDirectory';

const REPOSITORY_ROOT = resolve(__dirname, '..', '..', '..');
const FIFTEEN_MINUTES_IN_MILLISECONDS = 15 * 60 * 1000;
const BYTECODE_DIRECTORY = '__pycache__';
const LEFTOVERS = ['requirements.txt', '.lock', 'bin', '.uv'];
const UV_UNAVAILABLE_OUTPUT = 'uv: command not found';

jest.setTimeout(FIFTEEN_MINUTES_IN_MILLISECONDS);

function relativeEntriesUnder(directory: string): string[] {
    return readdirSync(directory, { recursive: true, encoding: 'utf8' });
}

describeWithDocker('Docker bundling of the crawlio asset', () => {
    let scratch: ScratchDirectory;
    let stagedAsset: string;

    beforeAll(() => {
        scratch = ScratchDirectory.create('docker-bundling');
        const synthesis = LambdaCodeSynthesis.run(
            scratch.resolve('synthesis'),
            () => CrawlioPythonCode.fromUvWorkspace(REPOSITORY_ROOT, { runner: FakeCommandRunner.withoutUv(UV_UNAVAILABLE_OUTPUT) }),
            {}
        );
        stagedAsset = synthesis.assetSourcePath;
    });

    afterAll(() => {
        scratch.remove();
    });

    it('is a different directory from the repository, holding the bundle', () => {
        expect(stagedAsset).not.toBe(REPOSITORY_ROOT);
        expect(existsSync(stagedAsset)).toBe(true);
    });

    it('holds the crawlio handlers copied from the sources', () => {
        expect(existsSync(join(stagedAsset, 'crawlio', 'handlers', '__init__.py'))).toBe(true);
    });

    it('holds the pyarrow dependency', () => {
        expect(existsSync(join(stagedAsset, 'pyarrow'))).toBe(true);
    });

    it('holds a dist-info directory for every wheel in the locked requirements', () => {
        expect(LockedRequirements.exportedFrom(REPOSITORY_ROOT).missingDistInfoIn(stagedAsset)).toEqual([]);
    });

    it.each(LEFTOVERS)('does not hold %s', (leftover) => {
        expect(existsSync(join(stagedAsset, leftover))).toBe(false);
    });

    it('holds no __pycache__ directory', () => {
        expect(relativeEntriesUnder(stagedAsset).filter((entry) => entry.split('/').includes(BYTECODE_DIRECTORY))).toEqual([]);
    });

    it('is within the unzipped size limit', () => {
        const { bytes, limitBytes } = new BundleSizeCheck().verdict(stagedAsset);

        expect(bytes).toBeGreaterThan(0);
        expect(bytes).toBeLessThanOrEqual(limitBytes);
    });

    it('holds no build path of the workspace', () => {
        expect(new BuildPathScan(REPOSITORY_ROOT).leaksIn(stagedAsset)).toEqual([]);
    });
});
