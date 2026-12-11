import { Stack } from 'aws-cdk-lib';
import { IFunction } from 'aws-cdk-lib/aws-lambda';
import { SqsEventSource } from 'aws-cdk-lib/aws-lambda-event-sources';
import { EventType, IBucket } from 'aws-cdk-lib/aws-s3';
import { ITopic } from 'aws-cdk-lib/aws-sns';
import { SqsSubscription } from 'aws-cdk-lib/aws-sns-subscriptions';
import { IQueue } from 'aws-cdk-lib/aws-sqs';
import { IStateMachine } from 'aws-cdk-lib/aws-stepfunctions';
import { Construct } from 'constructs';
import { ArchiveLocation } from './ArchiveLocation';
import { CrawlioAlarms } from './CrawlioAlarms';
import { CrawlioEnvironment } from './CrawlioEnvironment';
import { CrawlioFunctions } from './CrawlioFunctions';
import { CrawlioPermissions } from './CrawlioPermissions';
import { CrawlioProps, ReceiveFromOptions } from './CrawlioProps';
import { CrawlioPropsValidator } from './CrawlioPropsValidator';
import { CrawlioQueues } from './CrawlioQueues';
import { CrawlioSettings } from './CrawlioSettings';
import { INGEST_BATCHING_WINDOW, INGEST_TIMEOUT } from './CrawlioTimeouts';
import { NotificationSenders } from './NotificationSenders';
import { ReceivedPrefixes } from './ReceivedPrefixes';
import { ReconcileWorkflow } from './ReconcileWorkflow';
import { SynthTimeResources } from './SynthTimeResources';

const INGEST_BATCH_SIZE = 10;
const SOURCE_EVENT_TYPES = [EventType.OBJECT_CREATED, EventType.OBJECT_REMOVED, EventType.LIFECYCLE_EXPIRATION];

export class Crawlio extends Construct {
    readonly ingestQueue: IQueue;
    readonly deadLetterQueue: IQueue;
    readonly ingestFunction: IFunction;
    readonly reconcileTableStateMachine: IStateMachine;
    readonly reconcileAllStateMachine: IStateMachine;
    private readonly receivedPrefixes = new ReceivedPrefixes();
    private readonly notificationSenders: NotificationSenders;
    constructor(scope: Construct, id: string, props: CrawlioProps) {
        super(scope, id);

        new CrawlioPropsValidator(this, props).validate();
        const settings = new CrawlioSettings(props);
        const archive = new ArchiveLocation(props.state.archiveBucket, props.state.archivePrefix);

        const queues = new CrawlioQueues(this, 'Queues', {
            ingestTimeout: INGEST_TIMEOUT,
            ingestBatchingWindow: INGEST_BATCHING_WINDOW
        });
        const functions = new CrawlioFunctions(this, 'Functions', {
            code: props.code,
            memorySize: settings.memorySize,
            managedPolicyQuota: settings.managedPolicyQuota,
            environment: new CrawlioEnvironment(props, settings, archive).variables,
            permissions: new CrawlioPermissions(this, props, archive)
        });
        this.ingestQueue = queues.ingestQueue;
        this.notificationSenders = new NotificationSenders(this.ingestQueue, Stack.of(this).account);
        this.deadLetterQueue = queues.deadLetterQueue;
        this.ingestFunction = functions.ingest;
        this.ingestFunction.addEventSource(this.ingestQueueEventSource(settings.maximumConcurrency));

        const reconcile = new ReconcileWorkflow(this, 'Reconcile', {
            functions,
            archive,
            itemConcurrency: settings.reconcileItemConcurrency,
            tableConcurrency: settings.reconcileTableConcurrency,
            toleratedFailurePercentage: settings.reconcileToleratedFailurePercentage,
            schedule: settings.reconcileSchedule
        });
        this.reconcileTableStateMachine = reconcile.reconcileTable;
        this.reconcileAllStateMachine = reconcile.reconcileAll;

        new CrawlioAlarms(this, 'Alarms', {
            deadLetterQueue: this.deadLetterQueue,
            scheduleDeadLetterQueue: reconcile.scheduleDeadLetterQueue,
            ingestQueue: this.ingestQueue,
            ingestFunction: this.ingestFunction,
            objectsTable: props.state.objectsTable,
            reconcileTable: this.reconcileTableStateMachine,
            reconcileAll: this.reconcileAllStateMachine,
            alarmTopic: props.alarmTopic
        });
    }

    receiveFrom(bucket: IBucket, prefix: string, options: ReceiveFromOptions = {}): void {
        new SynthTimeResources(this).requireBucket('receiveFrom bucket', bucket);
        const ingestQueueDestination = this.notificationSenders.destinationFor(bucket, options.ownerAccount);
        if (this.receivedPrefixes.includes(bucket, prefix)) {
            return;
        }
        this.receivedPrefixes.requireDisjoint(bucket, prefix);

        for (const eventType of SOURCE_EVENT_TYPES) {
            bucket.addEventNotification(eventType, ingestQueueDestination, { prefix });
        }
        this.receivedPrefixes.add(bucket, prefix);
    }

    subscribeTo(topic: ITopic): void {
        topic.addSubscription(new SqsSubscription(this.ingestQueue, { rawMessageDelivery: true }));
    }

    private ingestQueueEventSource(maxConcurrency: number): SqsEventSource {
        return new SqsEventSource(this.ingestQueue, {
            batchSize: INGEST_BATCH_SIZE,
            reportBatchItemFailures: true,
            maxBatchingWindow: INGEST_BATCHING_WINDOW,
            maxConcurrency
        });
    }
}
