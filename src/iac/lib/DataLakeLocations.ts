import { CrawlioDataLocation } from './CrawlioProps';
import { distinct } from './distinct';

export class DataLakeLocations {
    constructor(private readonly dataLocations: readonly CrawlioDataLocation[]) {}

    get mergedByBucket(): CrawlioDataLocation[] {
        const locationsByBucketArn = new Map<string, CrawlioDataLocation>();
        for (const { bucket, prefixes } of this.dataLocations) {
            const knownPrefixes = locationsByBucketArn.get(bucket.bucketArn)?.prefixes ?? [];
            locationsByBucketArn.set(bucket.bucketArn, { bucket, prefixes: distinct([...knownPrefixes, ...prefixes]) });
        }

        return [...locationsByBucketArn.values()];
    }
}
