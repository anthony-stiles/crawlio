import { CrawlioCatalogDatabase } from './CrawlioProps';
import { PolicyLiteralListValidator } from './PolicyLiteralListValidator';
import { PolicyLiteralValidator } from './PolicyLiteralValidator';

const GLUE_NAME_PATTERN = /^[a-z0-9_]{1,255}$/;

export class GlueCatalogValidator {
    constructor(private readonly databases: readonly CrawlioCatalogDatabase[]) {}

    validate(): void {
        const listedDatabases = new Set<string>();
        this.databases.forEach((database, index) => {
            const path = `catalog.databases[${index}]`;
            this.requireGlueName(path, database.name);
            this.requireNotListed(listedDatabases, path, 'database', database.name);
            this.requireTablesMatchingExclusivity(path, database);
            this.requireValidTables(path, database.tables ?? []);
        });
    }

    private requireGlueName(path: string, name: string): void {
        new PolicyLiteralValidator(path, name).validate();
        if (!GLUE_NAME_PATTERN.test(name)) {
            throw new Error(`${path} must match ${GLUE_NAME_PATTERN.source}, lowercase letters, digits and underscores of a-z0-9_ only, but was "${name}"`);
        }
    }

    private requireNotListed(listed: Set<string>, path: string, kind: string, name: string): void {
        if (listed.has(name)) {
            throw new Error(`${path} lists the ${kind} "${name}" again, so list each ${kind} once`);
        }
        listed.add(name);
    }

    private requireTablesMatchingExclusivity(path: string, { tables, exclusive = false }: CrawlioCatalogDatabase): void {
        if (exclusive && tables !== undefined) {
            throw new Error(`${path} is exclusive, which already allows every table of the database, so drop either exclusive or tables`);
        }
        if (!exclusive && (tables === undefined || tables.length === 0)) {
            throw new Error(`${path} must list at least one table in tables, or be exclusive to allow every table of the database`);
        }
    }

    private requireValidTables(databasePath: string, tables: readonly string[]): void {
        new PolicyLiteralListValidator(`${databasePath}.tables`, tables).requireKnownAtSynthTime();
        const listedTables = new Set<string>();
        tables.forEach((table, index) => {
            const path = `${databasePath}.tables[${index}]`;
            this.requireGlueName(path, table);
            this.requireNotListed(listedTables, path, 'table', table);
        });
    }
}
