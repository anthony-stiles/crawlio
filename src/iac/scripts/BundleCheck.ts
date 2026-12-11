import { mkdirSync, rmSync } from 'fs';
import { UvCrossInstall } from '../lib/UvCrossInstall';
import { BuildPathLeak, BuildPathScan } from './BuildPathScan';
import { BundleSizeCheck, BundleVerdict } from './BundleSizeCheck';

const BYTES_PER_MEBIBYTE = 1024 * 1024;
const MISSING_UV_MESSAGE = 'uv is not installed or not on the PATH, and this check never falls back to Docker. Install uv from https://docs.astral.sh/uv/ and run it again.';

function mebibytes(bytes: number): string {
    return (bytes / BYTES_PER_MEBIBYTE).toFixed(1);
}

function report(message: string): void {
    process.stdout.write(`${message}\n`);
}

function reportFailure(message: string): void {
    process.stderr.write(`${message}\n`);
}

export class BundleCheck {
    constructor(
        private readonly workspaceRoot: string,
        private readonly bundleDirectory: string,
        private readonly sizeCheck: BundleSizeCheck = new BundleSizeCheck()
    ) {}

    run(): number {
        try {
            return this.bundleAndMeasure();
        } catch (error) {
            reportFailure(error instanceof Error ? error.message : String(error));

            return 1;
        }
    }

    private bundleAndMeasure(): number {
        rmSync(this.bundleDirectory, { recursive: true, force: true });
        mkdirSync(this.bundleDirectory, { recursive: true });
        if (!new UvCrossInstall(this.workspaceRoot).tryBundle(this.bundleDirectory)) {
            reportFailure(MISSING_UV_MESSAGE);

            return 1;
        }

        const withinLimit = this.reportVerdict(this.sizeCheck.verdict(this.bundleDirectory));
        const holdsNoBuildPath = this.reportBuildPaths(new BuildPathScan(this.workspaceRoot).leaksIn(this.bundleDirectory));

        return withinLimit && holdsNoBuildPath ? 0 : 1;
    }

    private reportVerdict({ withinLimit, bytes, limitBytes }: BundleVerdict): boolean {
        report(`Unzipped bundle: ${bytes} bytes (${mebibytes(bytes)} MiB) in ${this.bundleDirectory}`);
        report(`Limit: ${limitBytes} bytes (${mebibytes(limitBytes)} MiB)`);
        if (!withinLimit) {
            reportFailure(`The bundle is ${mebibytes(bytes - limitBytes)} MiB over the limit`);

            return false;
        }
        report('The bundle is within the limit');

        return true;
    }

    private reportBuildPaths(leaks: readonly BuildPathLeak[]): boolean {
        for (const { file, path } of leaks) {
            reportFailure(`${file} contains the build path ${path}`);
        }
        if (leaks.length > 0) {
            return false;
        }
        report('The bundle holds no build path of the workspace');

        return true;
    }
}
