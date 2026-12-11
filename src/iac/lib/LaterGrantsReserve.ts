import { Fn } from 'aws-cdk-lib';
import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { WorstCasePolicySize } from './WorstCasePolicySize';

const QUEUE_CONSUMPTION_ACTIONS = [
    'sqs:ReceiveMessage',
    'sqs:ChangeMessageVisibility',
    'sqs:GetQueueUrl',
    'sqs:DeleteMessage',
    'sqs:GetQueueAttributes'
];
const CONSUMER_GRANT_HEADROOM = 1024;

export class LaterGrantsReserve {
    constructor(private readonly size: WorstCasePolicySize) {}

    get characters(): number {
        return this.size.ofStatement(this.ingestQueueConsumption()) + CONSUMER_GRANT_HEADROOM;
    }

    private ingestQueueConsumption(): PolicyStatement {
        return new PolicyStatement({
            actions: QUEUE_CONSUMPTION_ACTIONS,
            resources: [Fn.getAtt('IngestQueue', 'Arn').toString()]
        });
    }
}
