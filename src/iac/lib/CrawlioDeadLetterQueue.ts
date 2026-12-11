import { Duration } from 'aws-cdk-lib';
import { Queue, QueueEncryption } from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';

export const MAXIMUM_QUEUE_RETENTION = Duration.days(14);

export class CrawlioDeadLetterQueue extends Queue {
    constructor(scope: Construct, id: string) {
        super(scope, id, {
            encryption: QueueEncryption.SQS_MANAGED,
            enforceSSL: true,
            retentionPeriod: MAXIMUM_QUEUE_RETENTION
        });
    }
}
