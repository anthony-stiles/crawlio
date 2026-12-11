const MIN_LENGTH = 3;
const MAX_LENGTH = 63;
const ALLOWED_SHAPE = /^[a-z0-9][a-z0-9.-]*[a-z0-9]$/;
const IPV4_SHAPE = /^[0-9]{1,3}(\.[0-9]{1,3}){3}$/;
const ADJACENT_DOTS = '..';
const DOT_NEXT_TO_HYPHEN_PAIRS: readonly string[] = Object.freeze(['.-', '-.']);
const RESERVED_PREFIXES: readonly string[] = Object.freeze(['xn--', 'sthree-', 'amzn-s3-demo-']);
const RESERVED_SUFFIXES: readonly string[] = Object.freeze(['-s3alias', '--ol-s3', '.mrap', '--x-s3', '--table-s3']);

export class S3BucketName {
    private readonly value: string;

    constructor(value: string) {
        this.value = value;
    }

    violation(): string | undefined {
        return this.lengthViolation()
            ?? this.shapeViolation()
            ?? this.adjacentDotsViolation()
            ?? this.dotNextToHyphenViolation()
            ?? this.ipv4Violation()
            ?? this.reservedPrefixViolation()
            ?? this.reservedSuffixViolation();
    }

    private lengthViolation(): string | undefined {
        const isLengthAllowed = this.value.length >= MIN_LENGTH && this.value.length <= MAX_LENGTH;

        return isLengthAllowed ? undefined : `must be ${MIN_LENGTH} to ${MAX_LENGTH} characters long`;
    }

    private shapeViolation(): string | undefined {
        return ALLOWED_SHAPE.test(this.value)
            ? undefined
            : 'must use only lowercase letters, digits, dots and hyphens, and start and end with a letter or digit';
    }

    private adjacentDotsViolation(): string | undefined {
        return this.value.includes(ADJACENT_DOTS) ? 'must not contain adjacent dots' : undefined;
    }

    private dotNextToHyphenViolation(): string | undefined {
        return DOT_NEXT_TO_HYPHEN_PAIRS.some((pair) => this.value.includes(pair))
            ? 'must not have a dot next to a hyphen'
            : undefined;
    }

    private ipv4Violation(): string | undefined {
        return IPV4_SHAPE.test(this.value) ? 'must not be formatted like an IP address' : undefined;
    }

    private reservedPrefixViolation(): string | undefined {
        const prefix = RESERVED_PREFIXES.find((reserved) => this.value.startsWith(reserved));

        return prefix === undefined ? undefined : `must not start with the reserved prefix "${prefix}"`;
    }

    private reservedSuffixViolation(): string | undefined {
        const suffix = RESERVED_SUFFIXES.find((reserved) => this.value.endsWith(reserved));

        return suffix === undefined ? undefined : `must not end with the reserved suffix "${suffix}"`;
    }
}
