import { ConfigRuleGroup } from './ConfigRuleGroup';
import { CrawlioConfig, PartitionKey } from './CrawlioConfig';
import { PortablePatternGrammar, PortablePatternViolation } from './PortablePatternGrammar';
import { RepetitionFinder } from './RepetitionFinder';
import { messageAt, quoted } from './ValidationMessage';

export class PartitionKeyRules implements ConfigRuleGroup {
    private readonly repetitionFinder = new RepetitionFinder();
    private readonly grammar = new PortablePatternGrammar();

    check(config: CrawlioConfig): readonly string[] {
        return [
            ...this.violationsIn('/defaults', config.defaults.partitionKeys),
            ...config.tables.flatMap((table, index) => this.violationsIn(`/tables/${index}`, table.partitionKeys))
        ];
    }

    private violationsIn(scopePointer: string, keys: readonly PartitionKey[] = []): string[] {
        return [
            ...this.repeatedKeysIn(scopePointer, keys),
            ...this.uncompilablePatternsIn(scopePointer, keys)
        ];
    }

    private repeatedKeysIn(scopePointer: string, keys: readonly PartitionKey[]): string[] {
        const names = keys.map((key) => key.name);

        return this.repetitionFinder.find(names).map(({ index, firstIndex }) => messageAt(
            this.namePointer(scopePointer, index),
            `duplicate partition key ${quoted(names[index])}, first defined at ${this.namePointer(scopePointer, firstIndex)}`
        ));
    }

    private uncompilablePatternsIn(scopePointer: string, keys: readonly PartitionKey[]): string[] {
        return keys.flatMap(({ pattern }, index) => {
            if (pattern === undefined) {
                return [];
            }
            const problem = this.problemWith(pattern);
            if (problem === undefined) {
                return [];
            }

            return [messageAt(`${scopePointer}/partitionKeys/${index}/pattern`, `pattern ${quoted(pattern)} ${problem}`)];
        });
    }

    private problemWith(pattern: string): string | undefined {
        try {
            this.grammar.check(pattern);
            new RegExp(pattern, 'u');
        } catch (error) {
            if (error instanceof PortablePatternViolation) {
                return `is not portable: ${error.message}`;
            }
            if (error instanceof SyntaxError) {
                return 'is not a valid regular expression';
            }
            throw error;
        }

        return undefined;
    }

    private namePointer(scopePointer: string, keyIndex: number): string {
        return `${scopePointer}/partitionKeys/${keyIndex}/name`;
    }
}
