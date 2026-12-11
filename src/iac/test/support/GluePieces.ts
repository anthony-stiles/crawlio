import { CrawlioCatalogDatabase } from '../../lib';
import { GLUE_CATALOG_ARN, glueDatabaseArn, glueTableArn } from './GlueArns';
import { PolicyStatement, PolicyStatements } from './PolicyStatements';
import { RolePermissions } from './RolePermissions';
import { JsonValue } from './TemplateJson';

function glueAllowsIn(documents: readonly JsonValue[]): readonly PolicyStatement[] {
    return PolicyStatements.collectFrom(...documents).allowed.servicing('glue').all;
}

export function glueResourcesOf(databases: readonly CrawlioCatalogDatabase[]): string[] {
    const scoped = databases.flatMap(({ name, tables = [], exclusive = false }) => [
        glueDatabaseArn(name),
        ...(exclusive ? ['*'] : tables).map((table) => glueTableArn(name, table))
    ]);

    return [GLUE_CATALOG_ARN, ...scoped];
}

export class GluePieces {
    readonly inline: readonly PolicyStatement[];
    readonly managed: readonly PolicyStatement[];

    constructor(permissions: RolePermissions) {
        this.inline = glueAllowsIn(permissions.policyDocuments);
        this.managed = glueAllowsIn(permissions.managedPolicyDocuments);
    }

    get all(): PolicyStatement[] {
        return [...this.inline, ...this.managed];
    }

    get resources(): string[] {
        return this.all.flatMap((piece) => piece.resources);
    }
}
