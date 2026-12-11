import { Duration } from 'aws-cdk-lib';
import { Queue, QueueEncryption } from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { CrawlioDeadLetterQueue, MAXIMUM_QUEUE_RETENTION } from './CrawlioDeadLetterQueue';

const MAX_RECEIVE_COUNT = 10;
const VISIBILITY_TIMEOUT_MULTIPLIER = 6;

export interface CrawlioQueuesProps {
    readonly ingestTimeout: Duration;
    readonly ingestBatchingWindow: Duration;
}

export class CrawlioQueues extends Construct {
    readonly deadLetterQueue: Queue;
    readonly ingestQueue: Queue;

    constructor(scope: Construct, id: string, private readonly props: CrawlioQueuesProps) {
        super(scope, id);

        this.deadLetterQueue = new CrawlioDeadLetterQueue(this, 'DeadLetterQueue');
        this.ingestQueue = this.createIngestQueue();
    }

    private createIngestQueue(): Queue {
        return new Queue(this, 'IngestQueue', {
            encryption: QueueEncryption.SQS_MANAGED,
            enforceSSL: true,
            retentionPeriod: MAXIMUM_QUEUE_RETENTION,
            visibilityTimeout: this.visibilityTimeout(),
            deadLetterQueue: { queue: this.deadLetterQueue, maxReceiveCount: MAX_RECEIVE_COUNT }
        });
    }

    private visibilityTimeout(): Duration {
        const { ingestTimeout, ingestBatchingWindow } = this.props;

        return Duration.seconds(ingestTimeout.toSeconds() * VISIBILITY_TIMEOUT_MULTIPLIER + ingestBatchingWindow.toSeconds());
    }
}
