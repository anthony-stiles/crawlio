import {
    GLUE_DENIED_ACTIONS,
    GLUE_READ_ACTIONS,
    GLUE_TABLE_VERSION_ACTIONS,
    GLUE_UNCALLED_ACTIONS,
    GLUE_WRITE_ACTIONS
} from './CrawlioContract';
import { CrawlioResources } from './CrawlioResources';
import { patternsMatching } from './IamPattern';
import { PolicyStatements } from './PolicyStatements';
import { RolePermissions } from './RolePermissions';
import { sortedUnique } from './TemplateJson';

const KNOWN_GLUE_ACTIONS = [
    ...GLUE_READ_ACTIONS,
    ...GLUE_WRITE_ACTIONS,
    ...GLUE_UNCALLED_ACTIONS,
    ...GLUE_TABLE_VERSION_ACTIONS,
    ...GLUE_DENIED_ACTIONS
];
const WILDCARD_CHARACTER = /[*?]/;

export class GlueAllowances {
    private readonly statements: PolicyStatements;

    private constructor(allowed: PolicyStatements) {
        this.statements = allowed.where((statement) => KNOWN_GLUE_ACTIONS.some((action) => statement.grants(action)));
    }

    static inTemplate(resources: CrawlioResources): GlueAllowances {
        return new GlueAllowances(resources.allStatements().allowed);
    }

    static ofRole(permissions: RolePermissions): GlueAllowances {
        return new GlueAllowances(permissions.allowed);
    }

    get wildcardResources(): string[] {
        return this.statements.resources.filter((resource) => WILDCARD_CHARACTER.test(resource));
    }

    actionsAllowedOn(resource: string): string[] {
        const matching = this.statements.where((statement) => patternsMatching(statement.resources, resource).length > 0);

        return sortedUnique(KNOWN_GLUE_ACTIONS.filter((action) => matching.granting(action).size > 0));
    }

    isAllowedOn(resource: string): boolean {
        return this.actionsAllowedOn(resource).length > 0;
    }
}
