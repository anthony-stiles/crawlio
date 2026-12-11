const VERSION_SEPARATOR = '.';
const NUMERIC_PART = /^\d+$/;

export function isAtLeast(version: string, minimum: string): boolean {
    const versionParts = numericPartsOf(version);
    const minimumParts = numericPartsOf(minimum);
    const partCount = Math.max(versionParts.length, minimumParts.length);
    for (let index = 0; index < partCount; index++) {
        const difference = (versionParts[index] ?? 0) - (minimumParts[index] ?? 0);
        if (difference !== 0) {
            return difference > 0;
        }
    }

    return true;
}

function numericPartsOf(version: string): number[] {
    return version.split(VERSION_SEPARATOR).map((part) => {
        if (!NUMERIC_PART.test(part)) {
            throw new Error(`Expected a dot-separated numeric version but got ${JSON.stringify(version)}`);
        }

        return Number(part);
    });
}
