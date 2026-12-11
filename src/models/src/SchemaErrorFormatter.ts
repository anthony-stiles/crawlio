import { ErrorObject } from 'ajv/dist/2020';
import { messageAt, quoted } from './ValidationMessage';

type Describer = (error: ErrorObject) => string;

const REDUNDANT_KEYWORDS: readonly string[] = ['if'];
const NON_STRING_TAG_ERROR = 'tag';

export class SchemaErrorFormatter {
    private readonly describers = new Map<string, Describer>([
        ['additionalProperties', (error) => `${error.message}: ${quoted(this.paramOf(error, 'additionalProperty'))}`],
        ['enum', (error) => `${error.message}: ${this.listParamOf(error, 'allowedValues')}`],
        ['const', (error) => `${error.message}: ${this.paramOf(error, 'allowedValue')}`],
        ['discriminator', (error) => this.describeDiscriminator(error)]
    ]);

    format(errors: readonly ErrorObject[]): readonly string[] {
        const messages = errors
            .filter((error) => !REDUNDANT_KEYWORDS.includes(error.keyword))
            .map((error) => messageAt(error.instancePath, this.describe(error)));

        return [...new Set(messages)];
    }

    private describe(error: ErrorObject): string {
        const describer = this.describers.get(error.keyword);
        if (!describer) {
            return error.message ?? error.keyword;
        }

        return describer(error);
    }

    private describeDiscriminator(error: ErrorObject): string {
        const tagName = this.paramOf(error, 'tag');
        if (this.paramOf(error, 'error') === NON_STRING_TAG_ERROR) {
            return `must have a "${tagName}" property with a string value`;
        }

        return `has an unsupported "${tagName}" value ${quoted(this.paramOf(error, 'tagValue'))}`;
    }

    private paramOf(error: ErrorObject, name: string): string {
        const value: unknown = error.params[name];

        return String(value);
    }

    private listParamOf(error: ErrorObject, name: string): string {
        const values: unknown = error.params[name];

        return Array.isArray(values) ? values.join(', ') : String(values);
    }
}
