import { IBucket } from 'aws-cdk-lib/aws-s3';
import { IQueue } from 'aws-cdk-lib/aws-sqs';
import { BucketOwnerAccount } from './BucketOwnerAccount';
import { IngestQueueDestination } from './IngestQueueDestination';

export class NotificationSenders {
    private readonly destinationsByBucket = new Map<IBucket, IngestQueueDestination>();

    constructor(
        private readonly queue: IQueue,
        private readonly stackAccount: string
    ) {}

    destinationFor(bucket: IBucket, ownerAccount: string | undefined): IngestQueueDestination {
        const sourceAccount = new BucketOwnerAccount(bucket, this.stackAccount).resolve(ownerAccount);
        const known = this.destinationsByBucket.get(bucket);
        if (known === undefined) {
            return this.createDestination(bucket, sourceAccount);
        }
        this.requireSameOwner(bucket, known.sourceAccount, sourceAccount);

        return known;
    }

    private createDestination(bucket: IBucket, sourceAccount: string): IngestQueueDestination {
        const destination = new IngestQueueDestination(this.queue, sourceAccount);
        this.destinationsByBucket.set(bucket, destination);

        return destination;
    }

    private requireSameOwner(bucket: IBucket, receivedAccount: string, requestedAccount: string): void {
        if (receivedAccount !== requestedAccount) {
            throw new Error(
                `receiveFrom for bucket "${bucket.node.path}" resolves to the owner account "${requestedAccount}", but the bucket is already received for the owner account "${receivedAccount}", and a bucket has one owner`
            );
        }
    }
}
