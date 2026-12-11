import { ArnFormat, Stack } from 'aws-cdk-lib';
import { IBucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioCatalogDatabase } from '../../lib';
import {
    ARCHIVE_PREFIX,
    GLUE_READ_ACTIONS,
    GLUE_WRITE_ACTIONS,
    INGEST_QUEUE_CONSUME_ACTIONS,
    RECONCILE_PREFIX,
    STATE_READ_ACTIONS,
    STATE_READ_WRITE_ACTIONS
} from './CrawlioContract';
import { CrawlioFunctionName } from './CrawlioFunctions';
import { prefixesWithWildcardForms } from './BucketListings';
import { CrawlioTestProps } from './CrawlioTestProps';
import { canonicalForm, sortedUnique } from './TemplateJson';

export type ActionResources = Record<string, string[]>;

class GrantBook {
    private readonly resourcesByAction = new Map<string, string[]>();

    allow(actions: readonly string[], resources: readonly string[]): GrantBook {
        if (resources.length === 0) {
            return this;
        }
        for (const action of actions) {
            this.resourcesByAction.set(action, [...(this.resourcesByAction.get(action) ?? []), ...resources]);
        }

        return this;
    }

    toRecord(): ActionResources {
        return Object.fromEntries([...this.resourcesByAction].map(([action, resources]) => [action, sortedUnique(resources)]));
    }
}

export class RuntimeGrants {
    constructor(
        private readonly stack: Stack,
        private readonly props: CrawlioTestProps,
        private readonly ingestQueueArn: string
    ) {}

    allowedFor(name: CrawlioFunctionName): ActionResources {
        const grants = new GrantBook().allow(['s3:GetObject'], [this.configObject]);
        if (name === 'list_tables') {
            return grants.toRecord();
        }
        grants.allow(['s3:ListBucket'], this.dataBuckets);
        if (name === 'plan_table') {
            return grants
                .allow(STATE_READ_ACTIONS, [this.stateTableArn])
                .allow(GLUE_READ_ACTIONS, this.glueResources)
                .allow(['s3:PutObject'], [this.reconcilePlanObjects])
                .toRecord();
        }
        grants
            .allow(['s3:GetObject'], [...this.dataObjects, this.archiveObjects])
            .allow(['s3:GetObjectVersion'], this.dataObjects)
            .allow(['s3:PutObject'], [this.archiveObjects])
            .allow([...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS], this.glueResources)
            .allow(STATE_READ_WRITE_ACTIONS, this.stateTables)
            .allow(['kms:Decrypt'], this.dataEncryptionKeys)
            .allow(['events:PutEvents'], this.eventBuses);
        if (name === 'ingest') {
            grants.allow(INGEST_QUEUE_CONSUME_ACTIONS, [this.canonical(this.ingestQueueArn)]);
        }

        return grants.toRecord();
    }

    get listedPrefixesByBucket(): Record<string, string[]> {
        const prefixesByBucket = new Map<string, string[]>();
        for (const { bucket, prefixes } of this.props.dataLocations) {
            const bucketArn = this.canonical(bucket.bucketArn);
            prefixesByBucket.set(bucketArn, [...(prefixesByBucket.get(bucketArn) ?? []), ...prefixes]);
        }

        return Object.fromEntries([...prefixesByBucket].map(([bucketArn, prefixes]) => [bucketArn, prefixesWithWildcardForms(prefixes)]));
    }

    get glueResources(): string[] {
        const catalog = this.stack.formatArn({ service: 'glue', resource: 'catalog' });
        const databasesAndTables = this.props.catalog.databases.flatMap((database) => [
            this.glueArn('database', database.name),
            ...this.tableArnsOf(database)
        ]);

        return [catalog, ...databasesAndTables].map((arn) => this.canonical(arn));
    }

    get dataBuckets(): string[] {
        return this.props.dataLocations.map(({ bucket }) => this.canonical(bucket.bucketArn));
    }

    get dataObjects(): string[] {
        return this.props.dataLocations.flatMap(({ bucket, prefixes }) =>
            prefixes.map((prefix) => this.canonical(bucket.arnForObjects(`${prefix}*`)))
        );
    }

    get configObject(): string {
        const { bucket, key } = this.props.config;

        return this.canonical(bucket.arnForObjects(key));
    }

    get archiveObjects(): string {
        return this.canonical(this.archiveBucket.arnForObjects(`${ARCHIVE_PREFIX}*`));
    }

    get reconcilePlanObjects(): string {
        return this.canonical(this.archiveBucket.arnForObjects(`${RECONCILE_PREFIX}*`));
    }

    get stateTableArn(): string {
        return this.canonical(this.props.state.stateTable.tableArn);
    }

    get stateTableAndIndexes(): string[] {
        const { tableArn } = this.props.state.stateTable;

        return [this.canonical(tableArn), this.canonical(`${tableArn}/index/*`)];
    }

    get stateTables(): string[] {
        return [...this.stateTableAndIndexes, this.canonical(this.props.state.objectsTable.tableArn)];
    }

    get eventBuses(): string[] {
        return (this.props.eventBuses ?? []).map((eventBus) => this.canonical(eventBus.eventBusArn));
    }

    get dataEncryptionKeys(): string[] {
        return (this.props.dataEncryptionKeys ?? []).map((key) => this.canonical(key.keyArn));
    }

    private get archiveBucket(): IBucket {
        return this.props.state.archiveBucket;
    }

    private tableArnsOf({ name, tables = [], exclusive = false }: CrawlioCatalogDatabase): string[] {
        if (exclusive) {
            return [this.glueArn('table', `${name}/*`)];
        }

        return tables.map((table) => this.glueArn('table', `${name}/${table}`));
    }

    private glueArn(resource: string, resourceName: string): string {
        return this.stack.formatArn({ service: 'glue', resource, resourceName, arnFormat: ArnFormat.SLASH_RESOURCE_NAME });
    }

    private canonical(token: string): string {
        return canonicalForm(this.stack.resolve(token));
    }
}
