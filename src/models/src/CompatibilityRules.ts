import { ConfigRuleGroup } from './ConfigRuleGroup';
import { Compatibility, CompatibilityReader, CrawlioConfig, ScopedSettings } from './CrawlioConfig';
import { messageAt, quoted } from './ValidationMessage';

const UNKNOWN_READER: CompatibilityReader = 'unknown';

export class CompatibilityRules implements ConfigRuleGroup {
    check(config: CrawlioConfig): readonly string[] {
        return [
            ...this.unknownMixedWithNamedReadersIn('/defaults', config.defaults),
            ...config.tables.flatMap((table, index) => this.unknownMixedWithNamedReadersIn(`/tables/${index}`, table))
        ];
    }

    private unknownMixedWithNamedReadersIn(scopePointer: string, settings: ScopedSettings): string[] {
        const readers = this.readersOf(settings.compatibility);
        const mixesUnknownWithNamed = readers.includes(UNKNOWN_READER) && readers.some((reader) => reader !== UNKNOWN_READER);
        if (!mixesUnknownWithNamed) {
            return [];
        }

        return [messageAt(`${scopePointer}/compatibility/readers`, `reader ${quoted(UNKNOWN_READER)} must not be combined with named readers`)];
    }

    private readersOf(compatibility: Compatibility | undefined): readonly CompatibilityReader[] {
        return compatibility?.readers ?? [];
    }
}
