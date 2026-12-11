import { Ajv2020, Options, ValidateFunction } from 'ajv/dist/2020';
import schema from '../schema/crawlio-config.schema.json';
import { BucketNameRules } from './BucketNameRules';
import { ConfigSemanticRules } from './ConfigSemanticRules';
import { CrawlioConfig } from './CrawlioConfig';
import { JsonSnapshot } from './JsonSnapshot';
import { NestingDepthGuard } from './NestingDepthGuard';
import { PlainJsonGuard } from './PlainJsonGuard';
import { SchemaErrorFormatter } from './SchemaErrorFormatter';
import { TableLocations } from './TableLocations';

export type ConfigValidationResult =
    | { readonly valid: true; readonly config: CrawlioConfig }
    | { readonly valid: false; readonly errors: readonly string[] };

const AJV_OPTIONS: Options = {
    strict: true,
    strictRequired: false,
    allowUnionTypes: true,
    allErrors: true,
    discriminator: true
};

export class ConfigValidator {
    private readonly validateSchema: ValidateFunction<CrawlioConfig>;
    private readonly nestingDepthGuard = new NestingDepthGuard();
    private readonly plainJsonGuard = new PlainJsonGuard();
    private readonly errorFormatter = new SchemaErrorFormatter();
    private readonly tableLocations = new TableLocations();
    private readonly bucketNameRules = new BucketNameRules();
    private readonly semanticRules = new ConfigSemanticRules();

    constructor() {
        this.validateSchema = new Ajv2020(AJV_OPTIONS).compile<CrawlioConfig>(schema);
    }

    validate(input: unknown): ConfigValidationResult {
        const nonJsonProblems = this.plainJsonGuard.check(input);
        if (nonJsonProblems.length > 0) {
            return this.invalid(nonJsonProblems);
        }
        const nestingProblems = this.nestingDepthGuard.check(input);
        if (nestingProblems.length > 0) {
            return this.invalid(nestingProblems);
        }
        const snapshot = new JsonSnapshot(input).value();
        const bucketProblems = this.bucketNameRules.check(this.tableLocations.in(snapshot));
        if (!this.validateSchema(snapshot)) {
            return this.invalid([...this.errorFormatter.format(this.validateSchema.errors ?? []), ...bucketProblems]);
        }
        const violations = [...this.semanticRules.check(snapshot), ...bucketProblems];
        if (violations.length > 0) {
            return this.invalid(violations);
        }

        return { valid: true, config: snapshot };
    }

    private invalid(errors: readonly string[]): ConfigValidationResult {
        return { valid: false, errors };
    }
}
