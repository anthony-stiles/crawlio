import { Duration, RemovalPolicy } from 'aws-cdk-lib';
import { AttributeType, BillingMode, ITable, ProjectionType, Table, TableEncryption } from 'aws-cdk-lib/aws-dynamodb';
import { BlockPublicAccess, Bucket, BucketEncryption, IBucket, LifecycleRule } from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import { CrawlioStateValidator } from './CrawlioStateValidator';
import { TableRecovery } from './TableRecovery';

const PARTITION_KEY = { name: 'pk', type: AttributeType.STRING } as const;
const SORT_KEY = { name: 'sk', type: AttributeType.STRING } as const;
const SPARSE_INDEX_NAME = 'gsi1';
const SPARSE_INDEX_PARTITION_KEY = { name: 'gsi1pk', type: AttributeType.STRING } as const;
const SPARSE_INDEX_SORT_KEY = { name: 'gsi1sk', type: AttributeType.STRING } as const;
const OBJECT_RECEIPT_EXPIRY_ATTRIBUTE = 'expiresAt';
const DEFAULT_ARCHIVE_PREFIX = 'crawlio/';
const VERSION_EXPORT_FOLDER = 'versions/';
const NONCURRENT_VERSION_RETENTION = Duration.days(1);

interface StateTables {
    readonly stateTable: ITable;
    readonly objectsTable: ITable;
}

export interface CrawlioExistingTables {
    readonly stateTableName: string;
    readonly objectsTableName: string;
}

export interface CrawlioStateProps {
    readonly archiveBucket?: IBucket;
    readonly removalPolicy?: RemovalPolicy;
    readonly archivePrefix?: string;
    readonly versionExportRetention?: Duration;
    readonly pointInTimeRecovery?: boolean;
    readonly deletionProtection?: boolean;
    readonly acknowledgeRecoveryLoss?: boolean;
    readonly existingTables?: CrawlioExistingTables;
}

export class CrawlioState extends Construct {
    readonly stateTable: ITable;
    readonly objectsTable: ITable;
    readonly archiveBucket: IBucket;
    readonly archivePrefix: string;

    constructor(scope: Construct, id: string, props: CrawlioStateProps = {}) {
        super(scope, id);

        new CrawlioStateValidator(this, props).validate();
        const removalPolicy = props.removalPolicy ?? RemovalPolicy.RETAIN;
        const { stateTable, objectsTable } =
            props.existingTables === undefined
                ? this.createTables(removalPolicy, new TableRecovery(props))
                : this.importTables(props.existingTables);

        this.archivePrefix = props.archivePrefix ?? DEFAULT_ARCHIVE_PREFIX;
        this.stateTable = stateTable;
        this.objectsTable = objectsTable;
        this.archiveBucket = props.archiveBucket ?? this.createArchiveBucket(removalPolicy, props.versionExportRetention);
    }

    private createTables(removalPolicy: RemovalPolicy, tableRecovery: TableRecovery): StateTables {
        return {
            stateTable: this.createStateTable(removalPolicy, tableRecovery),
            objectsTable: this.createObjectsTable(removalPolicy, tableRecovery)
        };
    }

    private importTables({ stateTableName, objectsTableName }: CrawlioExistingTables): StateTables {
        return {
            stateTable: this.importTable('StateTable', stateTableName),
            objectsTable: this.importTable('ObjectsTable', objectsTableName)
        };
    }

    private importTable(id: string, tableName: string): ITable {
        return Table.fromTableAttributes(this, id, { tableName, globalIndexes: [SPARSE_INDEX_NAME]});
    }

    private createStateTable(removalPolicy: RemovalPolicy, { pointInTimeRecovery, deletionProtection }: TableRecovery): Table {
        const stateTable = new Table(this, 'StateTable', {
            partitionKey: PARTITION_KEY,
            sortKey: SORT_KEY,
            billingMode: BillingMode.PAY_PER_REQUEST,
            pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: pointInTimeRecovery },
            deletionProtection,
            encryption: TableEncryption.AWS_MANAGED,
            removalPolicy
        });

        this.addSparseIndex(stateTable);

        return stateTable;
    }

    private createObjectsTable(removalPolicy: RemovalPolicy, { pointInTimeRecovery, deletionProtection }: TableRecovery): Table {
        const objectsTable = new Table(this, 'ObjectsTable', {
            partitionKey: PARTITION_KEY,
            sortKey: SORT_KEY,
            billingMode: BillingMode.PAY_PER_REQUEST,
            pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: pointInTimeRecovery },
            deletionProtection,
            encryption: TableEncryption.AWS_MANAGED,
            timeToLiveAttribute: OBJECT_RECEIPT_EXPIRY_ATTRIBUTE,
            removalPolicy
        });
        this.addSparseIndex(objectsTable);

        return objectsTable;
    }

    private addSparseIndex(table: Table): void {
        table.addGlobalSecondaryIndex({
            indexName: SPARSE_INDEX_NAME,
            partitionKey: SPARSE_INDEX_PARTITION_KEY,
            sortKey: SPARSE_INDEX_SORT_KEY,
            projectionType: ProjectionType.ALL
        });
    }

    private createArchiveBucket(removalPolicy: RemovalPolicy, versionExportRetention?: Duration): Bucket {
        return new Bucket(this, 'ArchiveBucket', {
            blockPublicAccess: BlockPublicAccess.BLOCK_ALL,
            enforceSSL: true,
            encryption: BucketEncryption.S3_MANAGED,
            versioned: true,
            lifecycleRules: this.versionExportLifecycleRules(versionExportRetention),
            removalPolicy
        });
    }

    private versionExportLifecycleRules(versionExportRetention?: Duration): LifecycleRule[] {
        if (versionExportRetention === undefined) {
            return [];
        }

        return [
            {
                enabled: true,
                prefix: `${this.archivePrefix}${VERSION_EXPORT_FOLDER}`,
                expiration: versionExportRetention,
                noncurrentVersionExpiration: NONCURRENT_VERSION_RETENTION
            }
        ];
    }
}
