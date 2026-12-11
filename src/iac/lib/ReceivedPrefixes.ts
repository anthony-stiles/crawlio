import { IBucket } from 'aws-cdk-lib/aws-s3';

export class ReceivedPrefixes {
    private readonly prefixesByBucket = new Map<IBucket, string[]>();

    includes(bucket: IBucket, prefix: string): boolean {
        return this.prefixesOf(bucket).includes(prefix);
    }

    requireDisjoint(bucket: IBucket, prefix: string): void {
        const overlapped = this.prefixesOf(bucket).find((received) => received.startsWith(prefix) || prefix.startsWith(received));
        if (overlapped !== undefined) {
            throw new Error(`receiveFrom prefix "${prefix}" overlaps the prefix "${overlapped}" already received for the bucket, S3 rejects overlapping notification filters`);
        }
    }

    add(bucket: IBucket, prefix: string): void {
        this.prefixesByBucket.set(bucket, [...this.prefixesOf(bucket), prefix]);
    }

    private prefixesOf(bucket: IBucket): string[] {
        return this.prefixesByBucket.get(bucket) ?? [];
    }
}
