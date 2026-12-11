import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { Construct } from 'constructs';
import { ArchiveLocation } from './ArchiveLocation';
import { chunked } from './chunked';
import { CrawlioDataLocation, CrawlioProps } from './CrawlioProps';
import { DataLakeLocations } from './DataLakeLocations';
import { distinct } from './distinct';
import { GlueCatalogPermissions } from './GlueCatalogPermissions';

const MAXIMUM_RESOURCES_PER_STATEMENT = 10;
const LAKE_READ_ACTIONS = ['s3:GetObject', 's3:GetObjectVersion'];
const STATE_READ_ACTIONS = ['dynamodb:GetItem'];
const STATE_RECORD_ACTIONS = ['dynamodb:PutItem'];
const STATE_READ_WRITE_ACTIONS = ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem', 'dynamodb:Query'];

function prefixWithWildcardForm(prefix: string): string[] {
    return [prefix, `${prefix}*`];
}

export class CrawlioPermissions {
    private readonly catalog: GlueCatalogPermissions;
    private readonly lakeLocations: CrawlioDataLocation[];

    constructor(
        scope: Construct,
        private readonly props: CrawlioProps,
        private readonly archive: ArchiveLocation
    ) {
        this.catalog = new GlueCatalogPermissions(scope, props.catalog.databases);
        this.lakeLocations = new DataLakeLocations(props.dataLocations).mergedByBucket;
    }

    ingest(): PolicyStatement[] {
        return this.registeringPartitions();
    }

    listTables(): PolicyStatement[] {
        return [this.allowConfigRead(), this.catalog.denyDeletion()];
    }

    planTable(): PolicyStatement[] {
        return [
            this.allowConfigRead(),
            ...this.allowLakeListing(),
            this.catalog.allowRead(),
            this.catalog.denyDeletion(),
            this.allowStateRead(),
            this.allowPlanWrite()
        ];
    }

    applyPartition(): PolicyStatement[] {
        return this.registeringPartitions();
    }

    summarizeRun(): PolicyStatement[] {
        return [this.allowReconcileResultsRead(), this.allowRunRecording(), this.catalog.denyDeletion()];
    }

    private registeringPartitions(): PolicyStatement[] {
        return [
            this.allowConfigRead(),
            ...this.allowLakeRead(),
            ...this.allowLakeListing(),
            ...this.allowDataDecryption(),
            this.catalog.allowReadWrite(),
            this.catalog.denyDeletion(),
            this.allowStateReadWrite(),
            this.allowArchiveReadWrite(),
            ...this.allowPublishing()
        ];
    }

    private allowConfigRead(): PolicyStatement {
        const { bucket, key } = this.props.config;

        return new PolicyStatement({
            actions: ['s3:GetObject'],
            resources: [bucket.arnForObjects(key)]
        });
    }

    private allowLakeRead(): PolicyStatement[] {
        const dataObjectArns = this.lakeLocations.flatMap(({ bucket, prefixes }) =>
            prefixes.map((prefix) => bucket.arnForObjects(`${prefix}*`))
        );

        return chunked(dataObjectArns, MAXIMUM_RESOURCES_PER_STATEMENT).map(
            (dataObjectArnChunk) => new PolicyStatement({ actions: LAKE_READ_ACTIONS, resources: dataObjectArnChunk })
        );
    }

    private allowLakeListing(): PolicyStatement[] {
        return this.lakeLocations.flatMap(({ bucket, prefixes }) =>
            chunked(prefixes, MAXIMUM_RESOURCES_PER_STATEMENT).map(
                (prefixChunk) =>
                    new PolicyStatement({
                        actions: ['s3:ListBucket'],
                        resources: [bucket.bucketArn],
                        conditions: { StringLike: { 's3:prefix': prefixChunk.flatMap(prefixWithWildcardForm) }}
                    })
            )
        );
    }

    private allowDataDecryption(): PolicyStatement[] {
        const keyArns = distinct((this.props.dataEncryptionKeys ?? []).map((key) => key.keyArn));

        return chunked(keyArns, MAXIMUM_RESOURCES_PER_STATEMENT).map(
            (keyArnChunk) => new PolicyStatement({ actions: ['kms:Decrypt'], resources: keyArnChunk })
        );
    }

    private allowStateReadWrite(): PolicyStatement {
        const { stateTable, objectsTable } = this.props.state;

        return new PolicyStatement({
            actions: STATE_READ_WRITE_ACTIONS,
            resources: [stateTable.tableArn, `${stateTable.tableArn}/index/*`, objectsTable.tableArn]
        });
    }

    private allowStateRead(): PolicyStatement {
        return new PolicyStatement({
            actions: STATE_READ_ACTIONS,
            resources: [this.props.state.stateTable.tableArn]
        });
    }

    private allowArchiveReadWrite(): PolicyStatement {
        return new PolicyStatement({
            actions: ['s3:GetObject', 's3:PutObject'],
            resources: [this.archive.objectsArn]
        });
    }

    private allowPlanWrite(): PolicyStatement {
        return new PolicyStatement({
            actions: ['s3:PutObject'],
            resources: [this.archive.reconcilePlanObjectsArn]
        });
    }

    private allowReconcileResultsRead(): PolicyStatement {
        return new PolicyStatement({
            actions: ['s3:GetObject'],
            resources: [this.archive.reconcileResultsObjectsArn]
        });
    }

    private allowRunRecording(): PolicyStatement {
        return new PolicyStatement({
            actions: STATE_RECORD_ACTIONS,
            resources: [this.props.state.stateTable.tableArn]
        });
    }

    private allowPublishing(): PolicyStatement[] {
        const eventBusArns = distinct((this.props.eventBuses ?? []).map((eventBus) => eventBus.eventBusArn));

        return chunked(eventBusArns, MAXIMUM_RESOURCES_PER_STATEMENT).map(
            (eventBusArnChunk) => new PolicyStatement({ actions: ['events:PutEvents'], resources: eventBusArnChunk })
        );
    }
}
