import { PolicyStatement, ServicePrincipal } from 'aws-cdk-lib/aws-iam';
import { BucketNotificationDestinationConfig, BucketNotificationDestinationType, IBucketNotificationDestination, IBucketRef } from 'aws-cdk-lib/aws-s3';
import { IQueue } from 'aws-cdk-lib/aws-sqs';
import { Construct, IDependable } from 'constructs';

const S3_SERVICE_PRINCIPAL = 's3.amazonaws.com';
const S3_SENDER_ACTIONS = ['sqs:SendMessage', 'sqs:GetQueueAttributes', 'sqs:GetQueueUrl'];

export class IngestQueueDestination implements IBucketNotificationDestination {
    private senderPolicy?: IDependable;

    constructor(
        private readonly queue: IQueue,
        readonly sourceAccount: string
    ) {}

    bind(_scope: Construct, bucket: IBucketRef): BucketNotificationDestinationConfig {
        this.senderPolicy ??= this.allowS3ToSendFrom(bucket);

        return {
            arn: this.queue.queueArn,
            type: BucketNotificationDestinationType.QUEUE,
            dependencies: [this.senderPolicy]
        };
    }

    private allowS3ToSendFrom(bucket: IBucketRef): IDependable {
        const { policyDependable } = this.queue.addToResourcePolicy(
            new PolicyStatement({
                principals: [new ServicePrincipal(S3_SERVICE_PRINCIPAL)],
                actions: S3_SENDER_ACTIONS,
                resources: [this.queue.queueArn],
                conditions: {
                    ArnEquals: { 'aws:SourceArn': bucket.bucketRef.bucketArn },
                    StringEquals: { 'aws:SourceAccount': this.sourceAccount }
                }
            })
        );
        if (policyDependable === undefined) {
            throw new Error('the ingest queue refused the resource policy statement that lets S3 send to it');
        }

        return policyDependable;
    }
}
