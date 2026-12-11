import { S3BucketName } from './S3BucketName';
import { TableLocation } from './TableLocations';
import { messageAt, quoted } from './ValidationMessage';

const S3_SCHEME = 's3://';
const PATH_SEPARATOR = '/';

export class BucketNameRules {
    check(locations: readonly TableLocation[]): readonly string[] {
        return locations.flatMap(({ index, uri }) => {
            const bucket = this.bucketOf(uri);
            const violation = new S3BucketName(bucket).violation();

            return violation === undefined ? [] : [this.violationMessage(index, bucket, violation)];
        });
    }

    hasValidBucket(uri: string): boolean {
        return new S3BucketName(this.bucketOf(uri)).violation() === undefined;
    }

    private bucketOf(uri: string): string {
        const [bucket] = uri.slice(S3_SCHEME.length).split(PATH_SEPARATOR);

        return bucket;
    }

    private violationMessage(index: number, bucket: string, violation: string): string {
        return messageAt(`/tables/${index}/location`, `invalid S3 bucket name ${quoted(bucket)}: ${violation}`);
    }
}
