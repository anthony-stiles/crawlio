const PACKAGE_SEPARATOR = '\n[[package]]\n';
const PURE_WHEEL_HASH = /\{ url = "[^"]*-none-any\.whl", hash = "sha256:([0-9a-f]{64})"/;

interface PureWheelPackage {
    readonly packageName: string;
    readonly block: string;
    readonly hash: string;
}

function pureWheelPackageOf(lockText: string, packageName: string): PureWheelPackage | undefined {
    const block = lockText.split(PACKAGE_SEPARATOR).find((candidate) => candidate.startsWith(`name = "${packageName}"\n`));
    const [, hash] = PURE_WHEEL_HASH.exec(block ?? '') ?? [];

    return block === undefined || hash === undefined ? undefined : { packageName, block, hash };
}

export class LockedWheel {
    static among(lockText: string, packageNames: readonly string[]): LockedWheel {
        const found = packageNames.map((packageName) => pureWheelPackageOf(lockText, packageName)).find((candidate) => candidate !== undefined);
        if (found === undefined) {
            throw new Error(`The lock holds no pure wheel of ${packageNames.join(', ')}`);
        }

        return new LockedWheel(lockText, found);
    }

    private constructor(
        private readonly lockText: string,
        private readonly wheelPackage: PureWheelPackage
    ) {}

    get packageName(): string {
        return this.wheelPackage.packageName;
    }

    get hash(): string {
        return this.wheelPackage.hash;
    }

    get tamperedLockText(): string {
        const { block, hash } = this.wheelPackage;
        const wrongHash = hash.split('').reverse().join('');
        if (wrongHash === hash) {
            throw new Error(`The hash ${hash} reads the same backwards`);
        }

        return this.lockText.replace(block, () => block.replace(hash, wrongHash));
    }
}
