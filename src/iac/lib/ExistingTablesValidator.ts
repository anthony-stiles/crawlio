import { CrawlioExistingTables, CrawlioStateProps } from './CrawlioState';
import { PolicyLiteralValidator } from './PolicyLiteralValidator';

const TABLE_NAME_PATTERN = /^[a-zA-Z0-9_.-]{3,255}$/;
const PROPS_OF_CREATED_TABLES: readonly (keyof CrawlioStateProps)[] = ['pointInTimeRecovery', 'deletionProtection', 'acknowledgeRecoveryLoss'];

export class ExistingTablesValidator {
    constructor(
        private readonly existingTables: CrawlioExistingTables,
        private readonly props: CrawlioStateProps
    ) {}

    validate(): void {
        this.requireNoPropsOfCreatedTables();
        this.requireTableName('existingTables.stateTableName', this.existingTables.stateTableName);
        this.requireTableName('existingTables.objectsTableName', this.existingTables.objectsTableName);
        this.requireDistinctTables();
    }

    private requireNoPropsOfCreatedTables(): void {
        const conflicting = PROPS_OF_CREATED_TABLES.filter((name) => this.props[name] !== undefined);
        if (conflicting.length > 0) {
            throw new Error(
                `${conflicting.join(', ')} cannot be combined with existingTables, because a restore carries over neither TTL, PITR nor deletion protection, so re-enable them on the restored tables yourself`
            );
        }
    }

    private requireTableName(path: string, tableName: string): void {
        new PolicyLiteralValidator(path, tableName).requireKnownAtSynthTime();
        if (!TABLE_NAME_PATTERN.test(tableName)) {
            throw new Error(`${path} must be 3 to 255 characters from a-z, A-Z, 0-9, "_", "-" and ".", but was "${tableName}"`);
        }
    }

    private requireDistinctTables(): void {
        const { stateTableName, objectsTableName } = this.existingTables;
        if (stateTableName === objectsTableName) {
            throw new Error(`existingTables.stateTableName and existingTables.objectsTableName must name different tables, but both were "${stateTableName}"`);
        }
    }
}
